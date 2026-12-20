import json
import asyncio
import requests
import random
import os
import threading
import time
from typing import List, Dict, Optional, Union


def _sweep_request(attempt, keys: List[str], models: List[str], rounds: int = 3) -> str:
    """
    Try every API key x model combination, sweeping up to `rounds` times with
    backoff (handles 429 rate limits). An empty extracted answer counts as a
    failure so reasoning models that spend all tokens thinking fall through
    to the next model instead of returning "" early.
    """
    last_error = None
    for round_idx in range(rounds):
        for key in keys:
            for model in models:
                try:
                    answer = attempt(key, model)
                except Exception as e:
                    last_error = e
                    continue
                if answer:
                    return answer
                last_error = "empty answer"
        if round_idx < rounds - 1:
            time.sleep(min(2 ** round_idx, 4))
    raise RuntimeError(f"All keys/models failed: {last_error}")


def extract_answer(raw: str) -> str:
    """Extract single answer word from AI response. Strip explanations, quotes, markdown."""
    raw = raw.replace('`', '').replace('"', '').replace("'", '')
    first_line = raw.strip().split('\n')[0].strip()
    # Take first word only
    words = first_line.split()
    if not words:
        return ''
    word = words[0].lower()
    # Remove trailing punctuation
    word = word.rstrip('.,;:!?')
    return word


# Multilingual word -> number map (strips spaces) for math sanitize fallback
def normalize_math_answer(query: str, answer: str) -> str:
    """
    If query is a coin/jar math question and answer is not plain digits,
    derive the numeric answer from the numbers present in the question.
    Returns the answer unchanged unless it can be safely normalized.
    """
    import re

    coin_re = re.compile(
        r"coins?\b|pièces?\b|monedas?\b|moedas?\b|jar\b|bocal\b"
        r"|tarro\b|frasco\b|pote\b",
        re.IGNORECASE,
    )
    if not coin_re.search(query):
        # not a coin math question
        return answer
    # math answer is digits -> keep as is
    if re.fullmatch(r"\d+", answer):
        return answer
    # Try to parse the answer word; fall back to summing numbers in the query.
    nums = re.findall(r"\d+", query)
    if not nums:
        return answer
    total = sum(int(n) for n in nums)
    return str(total)


_POS_MAP = {
    "first": 1, "second": 2, "third": 3, "fourth": 4,
    "fifth": 5, "sixth": 6, "seventh": 7,
}


def _next_letter(ch: str) -> str:
    if ch.islower():
        return chr((ord(ch) - 97 + 1) % 26 + 97)
    if ch.isupper():
        return chr((ord(ch) - 65 + 1) % 26 + 65)
    return ch


def _local_letter_answer(query: str):
    """Handle: 'change the third letter to the next alphabet letter in the word X'."""
    import re

    mw = re.search(r"\bin the word\s+([a-zA-Z]+)", query)
    mp = re.search(r"\b(first|second|third|fourth|fifth|sixth|seventh) letter\b", query)
    if not mw or not mp:
        return None
    word = mw.group(1)
    p = _POS_MAP[mp.group(1)]
    if p < 1 or p > len(word):
        return None
    return word[: p - 1] + _next_letter(word[p - 1]) + word[p:]


def _local_erase_answer(query: str):
    """Handle: 'erase each occurrence of 4 in 855468.' / remove/delete/supprime/retire..."""
    import re

    m = re.search(
        r"\b(?:erase|delete|remove|supprime|retire|efface)\b.*?\b(?:of|de)\s*(\d).*?\b(?:in|dans|de|from)\s+(\d+)\b",
        query,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    digit = m.group(1)
    number = m.group(2)
    result = number.replace(digit, "")
    return result if result else None


def _local_reverse_answer(query: str):
    """Handle: 'remove the first and last letters then reverse only the remaining letters in the word X'."""
    import re

    m = re.search(r"reverse[^.]*?\bin the word\s+([a-zA-Z]+)", query, re.IGNORECASE)
    if not m:
        return None
    word = m.group(1)
    if len(word) < 3:
        return None
    return word[1:-1][::-1]


def _local_time_answer(query: str):
    """Handle: 'starting at 2:00, how many hours pass by 10:00?' and 'how many hours pass from 5:00 to 6:00?'"""
    import re

    times = re.findall(r"\b(\d{1,2}):(\d{2})\b", query)
    if len(times) != 2:
        return None
    h1 = int(times[0][0])
    h2 = int(times[1][0])
    base = re.search(r"\b(?:from|starting)\s+at\s+(\d{1,2}):", query, re.IGNORECASE)
    if base:
        h1 = int(base.group(1))
    return str(h2 - h1)


def local_answer(query: str):
    """Deterministic solver for question types that need no AI. Returns None if not handled."""
    q = (query or "").lower()
    for fn in (
        _local_letter_answer,
        _local_erase_answer,
        _local_reverse_answer,
        _local_time_answer,
    ):
        try:
            r = fn(q)
        except Exception:
            r = None
        if r is not None:
            return r
    # coin math: sum all numbers in the question
    import re

    coin_re = re.compile(
        r"coins?\b|pièces?\b|monedas?\b|moedas?\b|jar\b|bocal\b"
        r"|tarro\b|frasco\b|pote\b",
        re.IGNORECASE,
    )
    if coin_re.search(q):
        nums = re.findall(r"\d+", q)
        if nums:
            return str(sum(int(n) for n in nums))
    return None


class KnowledgeBase:
    def __init__(self, path: str = None):
        if path is None:
            # Default to knowledgebase.json in the solver directory
            current_dir = os.path.dirname(os.path.abspath(__file__))
            path = os.path.join(current_dir, "knowledgebase.json")
        self.path = path
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self):
        with self.lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except FileNotFoundError:
                return {}

    def get(self, question: str):
        with self.lock:
            return self.data.get(question.lower().strip())

    def set(self, question: str, answer: str):
        with self.lock:
            self.data[question.lower().strip()] = answer
            self._save_unsafe()

    def _save_unsafe(self):
        """Save without lock (assumes lock held by caller)."""
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[KnowledgeBase] Save error: {e}")


class GroqClient:
    def __init__(self, api_key: str, base_url: str):
        self.api_key = api_key
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        )
        # requests.Session is not documented thread-safe, and concurrent
        # captcha solvers share one client per API key.
        self._lock = threading.Lock()

    def create_completion(
        self, model: str, messages: List[Dict], max_tokens: int, temperature: float
    ):
        payload = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
            "temperature": temperature,
        }
        try:
            with self._lock:
                response = self.session.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    timeout=30,
                )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            raise RuntimeError(f"Groq API error: {e}")


class GroqSolver:
    SYSTEM_PROMPT = """Solve hCaptcha text challenges. Output ONLY the answer.

The challenge has 2 parts:
- INSTRUCTION: What to do (e.g., "Count the number of animals", "Erase digit 3")
- DATA: The actual content to process

Types:
1. Counting: Count items matching criteria (animals, fruits, etc.) → answer with digits only
2. Math (jar/coin): answer ONLY with digits (e.g. "21"). NEVER spell out numbers
3. Erase digit: remove ALL occurrences of specified digit, return remaining digits
4. Letter change: replace ONLY the letter at the given position with next alphabet (a->b, z->a)
5. Word association (3 words): "none" if no common category
6. Trivia: same language as question

Example:
INSTRUCTION: "Count the number of animals listed below."
DATA: "chair, locust, microscope, bowl, tent"
Answer: 1 (only "locust" is an animal)

NO explanations. NO markdown. ONLY the answer word/number."""

    def __init__(self, api_keys: Union[List[str], str], kb: KnowledgeBase):
        if isinstance(api_keys, str):
            self.api_keys = [api_keys]
        elif isinstance(api_keys, list):
            self.api_keys = [k for k in api_keys if isinstance(k, str) and k.strip()]
        else:
            self.api_keys = []
        
        self.base_url = "https://api.groq.com/openai/v1"
        self.models = [
            "openai/gpt-oss-20b",
            "openai/gpt-oss-120b",
        ]
        self.kb = kb
        # Reuse one HTTP client (and its connection pool) per API key across attempts.
        self._clients = {}

    async def answer(self, query: str) -> str:
        local = local_answer(query)
        if local is not None:
            self.kb.set(query, local)
            return local
        cached = self.kb.get(query)
        if cached:
            return cached

        def attempt(key: str, model: str) -> str:
            # Runs in an executor thread; a concurrent first use of the same key
            # may create a second client, but the dict write is atomic and the
            # race is benign (last writer wins, no shared mutable state).
            client = self._clients.get(key)
            if client is None:
                client = GroqClient(key, self.base_url)
                self._clients[key] = client
            response = client.create_completion(
                model=model,
                messages=[
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    {"role": "user", "content": query},
                ],
                max_tokens=1024,
                temperature=0,
            )
            raw = response["choices"][0]["message"]["content"] or ""
            return normalize_math_answer(query, extract_answer(raw))

        try:
            loop = asyncio.get_running_loop()
            answer = await loop.run_in_executor(
                None, lambda: _sweep_request(attempt, self.api_keys, self.models)
            )
            print(f"   [AI] Q: {query[:50]}... -> A: '{answer}'")
            self.kb.set(query, answer)
            return answer
        except Exception as e:
            print(f"[GroqSolver] Error: {e}")
            return ""


class OpenRouterSolver:
    SYSTEM_PROMPT = """Solve hCaptcha text challenges. Output ONLY the answer.

1. Math (jar/coin): answer ONLY with digits (e.g. "21"). NEVER spell out numbers in ANY language (one, eleven, vingt, cinco, quinze, vinte...).
2. Erase digit: remove ALL occurrences, return remaining digits
3. Letter change: replace ONLY the letter at the given position with next alphabet (a->b, z->a)
4. Word association (3 words): "none" if no common category
5. Trivia: same language as question

NO explanations. NO markdown. ONLY the answer word/number."""

    def __init__(self, api_keys: Union[List[str], str], kb: KnowledgeBase):
        if isinstance(api_keys, str):
            self.api_keys = [api_keys]
        elif isinstance(api_keys, list):
            self.api_keys = [k for k in api_keys if isinstance(k, str) and k.strip()]
        else:
            self.api_keys = []
        self.kb = kb
        self.models = [
            "google/gemma-4-31b-it:free",
            "inclusionai/ling-3.0-flash",
        ]

    def get_random_key(self):
        if not self.api_keys:
            raise RuntimeError("No API keys available")
        return random.choice(self.api_keys)

    async def answer(self, query: str) -> str:
        local = local_answer(query)
        if local is not None:
            self.kb.set(query, local)
            return local
        cached = self.kb.get(query)
        if cached:
            return cached

        def attempt(key: str, model: str) -> str:
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    {"role": "user", "content": query},
                ],
                "max_tokens": 1024,
                "temperature": 0,
            }
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            }
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=30,
            )
            response.raise_for_status()
            raw = response.json()["choices"][0]["message"]["content"] or ""
            return normalize_math_answer(query, extract_answer(raw))

        try:
            loop = asyncio.get_running_loop()
            answer = await loop.run_in_executor(
                None, lambda: _sweep_request(attempt, self.api_keys, self.models)
            )
            print(f"   [AI] Q: {query[:50]}... -> A: '{answer}'")
            self.kb.set(query, answer)
            return answer
        except Exception as e:
            print(f"[OpenRouterSolver] Error: {e}")
            return ""


class AIAssistant:
    def __init__(self, config: dict = None):
        """
        Initializes the AI Assistant.
        If config is None, it will load from config.json.
        """
        if config is None:
            config = self._load_config()

        self.config = config
        solver_config = config.get("solver", {})
        self.service = solver_config.get("ai_service", "groq")
        self.api_keys = solver_config.get("ai_api_key", [])
        
        if isinstance(self.api_keys, str):
            self.api_keys = [self.api_keys]

        self.kb = KnowledgeBase()
        
        if self.service == "groq":
            self.solver = GroqSolver(self.api_keys, self.kb)
        else:
            self.solver = OpenRouterSolver(self.api_keys, self.kb)

    def _load_config(self):
        # Try to find config.json in various locations
        locations = [
            "config.json",
            os.path.join(os.path.dirname(__file__), "..", "config.json"),
            os.path.join(os.path.dirname(__file__), "..", "..", "config.json"),
        ]
        for loc in locations:
            if os.path.exists(loc):
                with open(loc, "r", encoding="utf-8") as f:
                    return json.load(f)
        return {}

    async def answer(self, query: str) -> str:
        return await self.solver.answer(query)
