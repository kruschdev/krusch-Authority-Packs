"""
The Pack Binder: Deterministic Jurisdiction & Temporal Authority Binding.
Resolves:
1. Jurisdiction entity extraction (city, state, county, court, as_of_date)
2. Temporal filtering (as_of_date vs effective_from / effective_to)
3. Confidence-gated refusal (never silently guess the nearest pack)
4. Multi-pack assembly with declared join plans
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
import time
from typing import Any, Callable, Dict, List, Optional, Pattern, Sequence, Tuple, Union

# Ensure monorepo lib-py is discoverable when running inside homelab
_MONOREPO_LIB_PY = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "lib-py"))
if os.path.isdir(_MONOREPO_LIB_PY) and _MONOREPO_LIB_PY not in sys.path:
    sys.path.insert(0, _MONOREPO_LIB_PY)


def _normalize_standalone_system_one_url(raw_url: Optional[str]) -> str:
    parts = [p.strip() for p in str(raw_url or "").split(",") if p.strip()]
    first = parts[0] if parts else "http://127.0.0.1:18080"
    base = first.rstrip("/").removesuffix("/v1/chat/completions").rstrip("/") or "http://127.0.0.1:18080"
    return base if base.endswith("/v1/systemone") else f"{base}/v1/systemone"


def _standalone_system_one(
    state: Any,
    questions: Dict[str, Dict[str, Any]],
    images: Optional[Sequence[Any]] = None,
    videos: Optional[Sequence[str]] = None,
    model: Optional[str] = None,
    endpoint: Optional[str] = None,
    timeout_s: float = 30.0,
    http_post: Optional[Callable[[str, Dict[str, Any], float], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if not isinstance(questions, dict) or not questions:
        raise ValueError("system_one() requires a non-empty questions dict")
    resolved_model = model if model is not None else (os.environ.get("SYSTEM_ONE_MODEL") or "vllm-d3:q4_k_m")
    resolved_endpoint = endpoint if endpoint is not None else (os.environ.get("SYSTEM_ONE_URL") or "http://127.0.0.1:18080")
    payload: Dict[str, Any] = {
        "state": state if isinstance(state, str) else json.dumps(state or {}, sort_keys=True, default=str),
        "questions": questions,
    }
    if resolved_model:
        payload["model"] = resolved_model
    if images:
        payload["images"] = list(images)
    if videos:
        payload["videos"] = list(videos)
    url = _normalize_standalone_system_one_url(resolved_endpoint)
    if http_post is not None:
        data = http_post(url, payload, timeout_s)
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise ValueError('System One response missing required "answers" object')
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return {
        "ok": True,
        "model": str(data.get("model") or resolved_model or ""),
        "answers": data["answers"],
        "usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
        },
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        "mode": "systemone",
    }


class _StandaloneSystem1Decider:
    def __init__(self, max_cache_size: int = 256, **default_kwargs: Any) -> None:
        self.default_kwargs = default_kwargs

    def decide(
        self,
        state: Any,
        question: str,
        choices: Optional[Sequence[str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        merged = {**self.default_kwargs, **kwargs}
        default_choices = merged.pop("choices", ("YES", "NO"))
        valid_choices = [str(c) for c in (default_choices if choices is None else choices)]
        http_post = merged.get("http_post")
        if merged.get("fallback") or (http_post is None and os.environ.get("CI") == "true"):
            uniform = round(1.0 / max(1, len(valid_choices)), 4)
            return {
                "choice": valid_choices[0],
                "confidence": uniform,
                "probabilities": {c: uniform for c in valid_choices},
                "mode": "deterministic_fallback",
            }
        try:
            res = _standalone_system_one(
                state=state,
                questions={
                    "decision": {
                        "type": "choice",
                        "instructions": question,
                        "criteria": {c: None for c in valid_choices},
                    }
                },
                model=merged.get("model"),
                endpoint=merged.get("endpoint"),
                timeout_s=float(merged.get("timeout_s", 15.0)),
                http_post=http_post,
            )
            ans = res["answers"].get("decision")
            if isinstance(ans, dict) and isinstance(ans.get("choice"), str) and ans["choice"] in valid_choices and isinstance(ans.get("probabilities"), dict):
                probs = {
                    c: round(max(0.0, min(1.0, float(ans["probabilities"].get(c, 0.0)))), 4)
                    for c in valid_choices
                    if not isinstance(ans["probabilities"].get(c, 0.0), bool)
                }
                if len(probs) == len(valid_choices):
                    ch = ans["choice"]
                    return {
                        "choice": ch,
                        "confidence": probs[ch],
                        "probabilities": probs,
                        "mode": "systemone",
                    }
        except Exception:
            pass
        uniform = round(1.0 / max(1, len(valid_choices)), 4)
        return {
            "choice": valid_choices[0],
            "confidence": uniform,
            "probabilities": {c: uniform for c in valid_choices},
            "mode": "deterministic_fallback",
        }


try:
    from krusch_toolkit.decide import System1Decider
except ImportError:
    System1Decider = _StandaloneSystem1Decider  # type: ignore

try:
    from krusch_toolkit.decide import system_one
except ImportError:
    system_one = _standalone_system_one  # type: ignore


@dataclass
class JurisdictionEntities:
    state: Optional[str] = None
    municipality: Optional[str] = None
    county: Optional[str] = None
    as_of_date: Optional[str] = None  # YYYY-MM-DD
    doc_type: Optional[str] = None
    domain: Optional[str] = None
    raw_query: str = ""
    confidence: float = 0.0


@dataclass
class PackBindingResult:
    status: str  # 'BOUND', 'REFUSED_AMBIGUOUS', 'REFUSED_OUT_OF_SCOPE', 'REFUSED_STALE_OR_PRE_EFFECTIVE'
    primary_pack_id: Optional[str] = None
    supporting_pack_ids: List[str] = field(default_factory=list)
    resolved_edition: Optional[str] = None
    as_of_date: Optional[str] = None
    join_plan: List[str] = field(default_factory=list)
    refusal_reason: Optional[str] = None
    entities: Optional[JurisdictionEntities] = None
    system1_intent: Optional[str] = None
    system1_confidence: float = 0.0
    preemption_signal: Optional[str] = None
    requires_municipal_ordinance_prob: float = 0.0


class PackRegistry:
    """In-memory catalog of available RAG packs with metadata and temporal bounds.

    Used by PackBinder and test suites to index packs by `pack_id` and enumerate
    candidate packs during deterministic jurisdiction/domain binding.
    Thread-safe via re-entrant lock (`self._lock`).
    """

    def __init__(self, initial_packs: Optional[Any] = None):
        self._lock = threading.RLock()
        self._packs: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            if isinstance(initial_packs, dict):
                for k, v in initial_packs.items():
                    if isinstance(v, dict):
                        self._packs[str(v.get("pack_id") or k)] = v
            elif isinstance(initial_packs, list):
                for item in initial_packs:
                    if isinstance(item, dict):
                        self.register(item)

    @classmethod
    def from_catalog(cls, catalog: Any) -> "PackRegistry":
        if isinstance(catalog, cls):
            return catalog
        return cls(initial_packs=catalog)

    def register(self, pack_dict: Dict[str, Any]) -> None:
        pack_id = pack_dict.get("pack_id")
        if not pack_id:
            raise ValueError("Pack missing pack_id")
        with self._lock:
            self._packs[pack_id] = pack_dict

    def get(self, pack_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._packs.get(pack_id)

    def all_packs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._packs.values())


class PackBinder:
    """
    Extracts jurisdiction and temporal entities, verifies against the registry,
    and returns a deterministic binding or an explicit refusal.
    """

    MAX_REGEX_INPUT_CHARS = 8192
    MAX_REGEX_TIMEOUT_MS = 100.0

    MUNICIPALITY_PATTERNS = {
        "Oakland": [r"\boakland\b", r"\balameda county\b", r"\bomc\b", r"\bmeasure ee\b"],
        "San Francisco": [r"\bsan francisco\b", r"\bs\.?f\.?\b", r"\bsf rent ordinance\b", r"\badmin(?:istrative)? code chapter 37\b"],
        "Los Angeles": [r"\blos angeles\b", r"\bl\.?a\.?\b", r"\blamc\b", r"\brso\b", r"\blahd\b"],
        "Berkeley": [r"\bberkeley\b", r"\bbmc\b", r"\bmeasure mm\b", r"\brent stabilization board\b"],
        "Santa Monica": [r"\bsanta monica\b", r"\bsmrr\b", r"\barticle xviii\b", r"\bsanta monica rent control\b"],
        "San Jose": [r"\bsan jose\b", r"\bsjmc\b", r"\baro\b", r"\btpo\b", r"\bsan jose housing\b"],
    }

    DOMAIN_PATTERNS = {
        "Financial Accounting & Revenue Recognition": [r"\basc\s{0,5}606\b", r"\basc\s{0,5}842\b", r"\brevenue recognition\b", r"\bgaap\b", r"\bperformance obligations?\b"],
        "Commercial SaaS & Enterprise Licensing": [r"\bsaas\b", r"\bsla uptime\b", r"\bmaster services agreement\b", r"\bmsa\b", r"\blimitation of liability\b"],
        "Vendor Procurement & Master Services Agreements": [
            r"\bprocurement\b", r"\bvendor agreement\b", r"\bnet[\s-]30\b", r"\bdeliverables?\b",
            r"\bclause\s{0,5}\d{1,6}\b", r"\bpenalty\b"
        ],
        "Criminal Law & Constitutional Procedure": [
            r"\bpenal code\b", r"\bsearch and seizure\b", r"\bsuppress(?:ion)?\b", r"\b1538\.5\b",
            r"\b995\b", r"\bhumphrey\b", r"\bbail\b", r"\bmiranda\b", r"\barrest\b",
            r"\bdeterminate sentenc(?:e|es|ing)\b", r"\btriad\b", r"\bbrady\b", r"\bfactual innocence\b"
        ],
        "California Commercial & Business Law": [
            r"\bnon-?compete\b", r"\b16600\b", r"\b1668\b", r"\b1717\b", r"\bexculpatory\b",
            r"\bliquidated damages\b", r"\bcommercial code\b", r"\bucc\b", r"\bfiduciary duty\b",
            r"\bbusiness judgment\b"
        ],
        "California Employment & Labor Law": [
            r"\blabor code\b", r"\bwage statement\b", r"\bpaystub\b", r"\b226\b", r"\b2802\b",
            r"\breimbursement\b", r"\bwhistleblower\b", r"\b1102\.5\b", r"\bmeal break\b",
            r"\brest break\b", r"\bwaiting time\b", r"\b203\b", r"\babc test\b", r"\bdynamex\b",
            r"\bindependent contractor\b"
        ],
        "California Intellectual Property & Trade Secrets Law": [
            r"\btrade secrets?\b", r"\bcutsa\b", r"\b3426\b", r"\bmisappropriation\b",
            r"\binvention assignment\b", r"\b2870\b", r"\bright of publicity\b", r"\b3344\b",
            r"\b2019\.210\b", r"\bparticularity\b"
        ],
        "California Consumer Protection & Privacy Law": [
            r"\bccpa\b", r"\bcpra\b", r"\b1798\.100\b", r"\b1798\.105\b", r"\bopt-?out\b",
            r"\bclra\b", r"\b1750\b", r"\b17200\b", r"\bunfair competition\b",
            r"\bautomatic renewal\b", r"\barl\b", r"\b17602\b"
        ],
        "California Tort & Civil Liability Law": [
            r"\b1714\b", r"\browland v\.? christian\b", r"\bcomparative fault\b",
            r"\bproposition 51\b", r"\b1431\.2\b", r"\bstrict products? liability\b",
            r"\bgovernment claims act\b", r"\b911\.2\b", r"\bpunitive damages\b",
            r"\b3294\b", r"\b335\.1\b", r"\bdelayed discovery\b"
        ],
        "California Corporate Governance & Securities Law": [
            r"\b1601\b", r"\b1602\b", r"\bshareholder inspection\b", r"\b2115\b",
            r"\bquasi-?california\b", r"\bahmanson\b", r"\brullca\b", r"\b17704\.09\b",
            r"\b17701\.10\b", r"\b25110\b", r"\b25401\b", r"\b25501\b",
            r"\binvoluntary dissolution\b", r"\b1800\b", r"\b2000\b"
        ],
    }

    DATE_PATTERNS = [
        r"\b(20\d{2}-\d{2}-\d{2})\b",
        r"\b(?:as of|effective|dated)\s{1,5}([A-Za-z]{3,12}\s{1,3}\d{1,2},?\s{1,3}\d{4})\b",
        r"\b(?:in|during|year)\s{1,5}(20\d{2})\b",
    ]

    COMPILED_MUNICIPALITY_PATTERNS: Dict[str, List[Pattern[str]]] = {
        muni: [re.compile(p) for p in pats]
        for muni, pats in MUNICIPALITY_PATTERNS.items()
    }

    COMPILED_DOMAIN_PATTERNS: Dict[str, List[Pattern[str]]] = {
        domain: [re.compile(p) for p in pats]
        for domain, pats in DOMAIN_PATTERNS.items()
    }

    COMPILED_DATE_PATTERNS: List[Pattern[str]] = [
        re.compile(p, re.IGNORECASE) for p in DATE_PATTERNS
    ]

    INTENT_TO_DOMAIN = {
        "FINANCIAL_ACCOUNTING": "Financial Accounting & Revenue Recognition",
        "COMMERCIAL_SAAS": "Commercial SaaS & Enterprise Licensing",
        "VENDOR_PROCUREMENT": "Vendor Procurement & Master Services Agreements",
        "CRIMINAL_DEFENSE": "Criminal Law & Constitutional Procedure",
        "COMMERCIAL_CONTRACTS": "California Commercial & Business Law",
        "EMPLOYMENT_LABOR": "California Employment & Labor Law",
        "INTELLECTUAL_PROPERTY": "California Intellectual Property & Trade Secrets Law",
        "CONSUMER_PRIVACY": "California Consumer Protection & Privacy Law",
        "TORT_LIABILITY": "California Tort & Civil Liability Law",
        "CORPORATE_GOVERNANCE": "California Corporate Governance & Securities Law",
    }

    CANONICAL_INTENTS: Tuple[str, ...] = (
        "TENANCY",
        "FINANCIAL_ACCOUNTING",
        "COMMERCIAL_SAAS",
        "VENDOR_PROCUREMENT",
        "CRIMINAL_DEFENSE",
        "COMMERCIAL_CONTRACTS",
        "EMPLOYMENT_LABOR",
        "INTELLECTUAL_PROPERTY",
        "CONSUMER_PRIVACY",
        "TORT_LIABILITY",
        "CORPORATE_GOVERNANCE",
        "OUT_OF_SCOPE",
    )

    DOMAIN_INTENT_CRITERIA: Dict[str, str] = {
        "TENANCY": (
            "California residential landlord-tenant law, eviction, rent control, Costa-Hawkins, "
            "AB 1482, owner move-in, Ellis Act, or security deposits"
        ),
        "FINANCIAL_ACCOUNTING": (
            "Financial accounting standards, ASC 606 revenue recognition, ASC 842 leases, "
            "GAAP, or performance obligations"
        ),
        "COMMERCIAL_SAAS": (
            "Commercial SaaS licensing, enterprise software agreements, SLA uptime commitments, "
            "or limitation of liability"
        ),
        "VENDOR_PROCUREMENT": (
            "Vendor procurement agreements, Net-30 payment terms, deliverables schedules, "
            "or procurement penalty clauses"
        ),
        "CRIMINAL_DEFENSE": (
            "California criminal law and constitutional procedure, Penal Code motions (1538.5, 995), "
            "bail, Miranda, Brady, or determinate sentencing"
        ),
        "COMMERCIAL_CONTRACTS": (
            "California commercial and business contracts, B&P Code 16600 non-competes, UCC, "
            "liquidated damages, or exculpatory clauses"
        ),
        "EMPLOYMENT_LABOR": (
            "California Labor Code, itemized wage statements (226), expense reimbursement (2802), "
            "meal/rest breaks, whistleblower (1102.5), or ABC test"
        ),
        "INTELLECTUAL_PROPERTY": (
            "California intellectual property, CUTSA trade secret misappropriation (3426), "
            "CCP 2019.210 particularity, Labor Code 2870 inventions, or right of publicity"
        ),
        "CONSUMER_PRIVACY": (
            "California consumer protection and privacy law, CCPA/CPRA (1798.100+), CLRA (1750+), "
            "UCL (17200), or Automatic Renewal Law (17602)"
        ),
        "TORT_LIABILITY": (
            "California tort and civil liability, Civil Code 1714 negligence, Rowland v. Christian, "
            "Prop 51 (1431.2), strict products liability, Government Claims Act, or punitive damages"
        ),
        "CORPORATE_GOVERNANCE": (
            "California Corporations Code, shareholder inspection (1601), Section 2115 quasi-CA corporations, "
            "RULLCA LLC fiduciary duties, or corporate securities (25110/25401/25501)"
        ),
        "OUT_OF_SCOPE": (
            "Non-legal query or topic outside the registered California statutory "
            "and enterprise commercial authority packs"
        ),
    }

    PREEMPTION_SIGNALS: Tuple[str, ...] = (
        "costa_hawkins_exempt_unit",
        "owner_move_in",
        "ellis_act_withdrawal",
        "statewide_ab1482",
        "municipal_rent_control",
        "non_tenancy",
    )

    PREEMPTION_SIGNAL_CRITERIA: Dict[str, str] = {
        "costa_hawkins_exempt_unit": (
            "Single-family dwelling, separable-title condominium, or post-1995 construction "
            "exempt from municipal rent caps under Costa-Hawkins (Cal. Civ. Code § 1954.52)"
        ),
        "owner_move_in": (
            "Landlord or qualified relative owner move-in (OMI) eviction subject to municipal "
            "ownership floors and occupancy duration mandates"
        ),
        "ellis_act_withdrawal": (
            "Permanent withdrawal of residential rental units from the rental market "
            "under the Ellis Act (Cal. Gov. Code § 7060 et seq.)"
        ),
        "statewide_ab1482": (
            "Statewide Tenant Protection Act (AB 1482 / Cal. Civ. Code §§ 1946.2, 1947.12) "
            "baseline rent cap or just-cause floor, or AB 12 security deposit ceiling (§ 1950.5)"
        ),
        "municipal_rent_control": (
            "Local municipal rent stabilization or just-cause eviction ordinance "
            "(SF Chapter 37, Oakland OMC 8.22, LA RSO, Berkeley BMC 13.76, Santa Monica Art. XVIII, San Jose TPO/ARO)"
        ),
        "non_tenancy": "Query does not involve residential tenancy or state-vs-municipal housing preemption",
    }

    REQUIRES_MUNICIPAL_ORDINANCE_INSTRUCTIONS = (
        "Does answering this legal query require binding a specific city/municipal ordinance "
        "(such as SF, Oakland, Berkeley, LA, Santa Monica, or San Jose) rather than statewide statute alone?"
    )

    def __init__(self, registry: Any, decider: Optional[Any] = None):
        self.registry = PackRegistry.from_catalog(registry)
        self._custom_decider = decider
        self.decider = decider or (System1Decider(fallback=True) if System1Decider else None)

    @staticmethod
    def _resolve_system_one_endpoint(endpoint: Optional[str] = None) -> str:
        return (
            endpoint
            or os.environ.get("SYSTEM_ONE_URL")
            or os.environ.get("LLAMA_FIRST_CHAIR_URL")
            or "http://127.0.0.1:18080"
        )

    @staticmethod
    def _resolve_system_one_model(model: Optional[str] = None) -> str:
        return model or os.environ.get("SYSTEM_ONE_MODEL") or "vllm-d3:q4_k_m"

    @staticmethod
    def _validate_strict_prob(val: Any) -> float:
        """Strictly validate a probability scalar (reject bool/NaN/Inf/non-numeric, clamp [0.0, 1.0])."""
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"Probability must be a finite int/float, got {type(val).__name__}")
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError("Probability must be finite (not NaN/Inf)")
        return round(max(0.0, min(1.0, fval)), 4)

    @classmethod
    def _validate_choice_answer(cls, ans: Any, allowed: Tuple[str, ...]) -> Dict[str, Any]:
        """Strictly validate a `/v1/systemone` choice answer against allowed canonical keys."""
        if not isinstance(ans, dict):
            raise ValueError("Choice answer must be a dict")
        choice = ans.get("choice")
        if not isinstance(choice, str) or choice not in allowed:
            raise ValueError(f"Invalid or out-of-set choice: {choice!r}")
        probs_raw = ans.get("probabilities")
        if not isinstance(probs_raw, dict) or not probs_raw:
            raise ValueError("Choice answer missing non-empty probabilities dict")
        allowed_set = set(allowed)
        validated_present: Dict[str, float] = {}
        for k, v in probs_raw.items():
            if not isinstance(k, str) or k not in allowed_set:
                raise ValueError(f"Out-of-set probability key: {k!r}")
            validated_present[k] = cls._validate_strict_prob(v)
        explicit_conf: Optional[float] = None
        if "confidence" in ans and ans["confidence"] is not None:
            explicit_conf = cls._validate_strict_prob(ans["confidence"])
        if choice not in validated_present and explicit_conf is None:
            raise ValueError(f"Selected choice {choice!r} missing probability/confidence")
        probabilities = {c: validated_present.get(c, 0.0) for c in allowed}
        if choice not in validated_present and explicit_conf is not None:
            probabilities[choice] = explicit_conf
        return {
            "choice": choice,
            "confidence": probabilities[choice],
            "probabilities": probabilities,
        }

    @classmethod
    def _validate_noul_answer(cls, ans: Any) -> float:
        """Strictly validate a `/v1/systemone` noul answer (`{'noul': float}`)."""
        if not isinstance(ans, dict) or "noul" not in ans:
            raise ValueError("Noul answer must be a dict containing 'noul'")
        return cls._validate_strict_prob(ans["noul"])

    @staticmethod
    def _build_peaked_distribution(chosen: str, confidence: float, choices: Tuple[str, ...]) -> Dict[str, float]:
        clamped = round(max(0.0, min(1.0, float(confidence))), 4)
        other_count = max(1, len(choices) - 1)
        rem = round(max(0.0, 1.0 - clamped) / other_count, 4)
        return {c: (clamped if c == chosen else rem) for c in choices}

    @classmethod
    def _safe_regex_search(
        cls,
        pattern: Union[str, Pattern[str]],
        text: str,
        flags: int = 0,
        max_chars: int = MAX_REGEX_INPUT_CHARS,
        timeout_ms: float = MAX_REGEX_TIMEOUT_MS,
    ) -> Optional[re.Match[str]]:
        """Execute a bounded-input regex search and enforce an execution-time ceiling."""
        bounded_text = text[:max_chars] if len(text) > max_chars else text
        start_ns = time.perf_counter_ns()
        if isinstance(pattern, re.Pattern):
            match = pattern.search(bounded_text)
        else:
            match = re.search(pattern, bounded_text, flags)
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        if elapsed_ms > timeout_ms:
            raise TimeoutError(f"Regex evaluation exceeded {timeout_ms:.1f}ms ceiling ({elapsed_ms:.2f}ms)")
        return match

    def _match_deterministic_intent(self, text_lower: str) -> Optional[Tuple[str, float]]:
        tenancy_keywords = (
            "evict",
            "rent",
            "tenant",
            "security deposit",
            "landlord",
            "lease",
            "habitability",
            "move-in",
            "move in",
            "costa-hawkins",
            "costa hawkins",
            "1954.52",
            "ellis act",
            "ab 1482",
            "ab1482",
        )
        if any(k in text_lower for k in tenancy_keywords):
            return ("TENANCY", 0.96)
        for intent_key, domain_name in self.INTENT_TO_DOMAIN.items():
            patterns = self.COMPILED_DOMAIN_PATTERNS.get(domain_name, [])
            if any(self._safe_regex_search(p, text_lower) for p in patterns):
                return (intent_key, 0.94)
        return None

    def _deterministic_preemption_and_ordinance(
        self,
        text_lower: str,
        domain_intent: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, float, Dict[str, float], float]:
        if domain_intent != "TENANCY":
            sig = "non_tenancy"
            conf = 0.95
            probs = self._build_peaked_distribution(sig, conf, self.PREEMPTION_SIGNALS)
            return (sig, conf, probs, 0.05)

        has_muni = bool((context or {}).get("municipality")) or any(
            any(self._safe_regex_search(p, text_lower) for p in pats)
            for pats in self.COMPILED_MUNICIPALITY_PATTERNS.values()
        )

        if any(
            k in text_lower
            for k in (
                "costa-hawkins",
                "costa hawkins",
                "1954.52",
                "single-family",
                "single family",
                "condominium",
                "condo",
                "post-1995",
                "separable title",
            )
        ):
            sig, conf = "costa_hawkins_exempt_unit", 0.92
        elif any(k in text_lower for k in ("ellis act", "7060", "withdraw from rental", "withdrawal from the rental")):
            sig, conf = "ellis_act_withdrawal", 0.92
        elif any(
            k in text_lower
            for k in ("owner move-in", "owner move in", "omi", "relative move-in", "relative move in")
        ):
            sig, conf = "owner_move_in", 0.92
        elif not has_muni and any(
            k in text_lower for k in ("ab 1482", "ab1482", "1946.2", "1947.12", "1950.5", "ab 12")
        ):
            sig, conf = "statewide_ab1482", 0.90
        else:
            sig, conf = "municipal_rent_control", 0.88

        probs = self._build_peaked_distribution(sig, conf, self.PREEMPTION_SIGNALS)
        rmo_prob = 0.35 if (sig == "statewide_ab1482" and not has_muni) else 0.92
        return (sig, conf, probs, rmo_prob)

    def _deterministic_legal_intake(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        start_time: Optional[float] = None,
    ) -> Dict[str, Any]:
        t0 = start_time if start_time is not None else time.perf_counter()
        text_lower = str(query or "")[: self.MAX_REGEX_INPUT_CHARS].lower()
        matched = self._match_deterministic_intent(text_lower)
        if matched is not None:
            domain_choice, domain_conf = matched
        elif (context or {}).get("municipality"):
            domain_choice, domain_conf = "TENANCY", 0.90
        else:
            domain_choice, domain_conf = "OUT_OF_SCOPE", 0.50

        domain_probs = self._build_peaked_distribution(domain_choice, domain_conf, self.CANONICAL_INTENTS)
        preemp_choice, preemp_conf, preemp_probs, rmo_prob = self._deterministic_preemption_and_ordinance(
            text_lower, domain_choice, context=context
        )
        return {
            "ok": True,
            "mode": "deterministic_fallback",
            "model": "deterministic",
            "domain_intent": domain_choice,
            "domain_confidence": domain_conf,
            "domain_probabilities": domain_probs,
            "choice": domain_choice,
            "confidence": domain_conf,
            "probabilities": domain_probs,
            "preemption_signal": preemp_choice,
            "preemption_confidence": preemp_conf,
            "preemption_probabilities": preemp_probs,
            "requires_municipal_ordinance_prob": rmo_prob,
            "requires_municipal_ordinance": rmo_prob >= 0.5,
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    def classify_query_intent(
        self,
        query: str,
        use_system1_llm: bool = False,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Classify query into canonical domain intents using deterministic regex gates
        or Sovereign System 1 (`/v1/systemone`) single-pass marginalization.
        """
        text_lower = str(query or "")[: self.MAX_REGEX_INPUT_CHARS].lower()
        choices = list(self.CANONICAL_INTENTS)

        if use_system1_llm and System1Decider is not None:
            resolved_endpoint = self._resolve_system_one_endpoint()
            resolved_model = self._resolve_system_one_model()
            decider_instance = (
                self._custom_decider
                if (self._custom_decider is not None and http_post is None)
                else System1Decider(
                    provider="systemone",
                    endpoint=resolved_endpoint,
                    model=resolved_model,
                    fallback=False,
                )
            )
            decide_kwargs: Dict[str, Any] = {}
            if http_post is not None:
                decide_kwargs["http_post"] = http_post
            res = decider_instance.decide(
                state=f"User Legal/Compliance Query: {query}",
                question="Which authority domain governs this query?",
                choices=choices,
                **decide_kwargs,
            )
            if res.get("mode") == "systemone":
                probs = res.get("probabilities", {})
                dist = probs if probs else res.get("distribution", {})
                return {
                    "choice": res.get("choice", "OUT_OF_SCOPE"),
                    "confidence": res.get("confidence", 0.0),
                    "probabilities": probs if isinstance(probs, dict) else {},
                    "distribution": dist if isinstance(dist, dict) else {},
                    "mode": "systemone",
                }
            matched_fallback = self._match_deterministic_intent(text_lower)
            if matched_fallback is not None:
                fb_choice, fb_conf = matched_fallback
                fb_probs = self._build_peaked_distribution(fb_choice, fb_conf, self.CANONICAL_INTENTS)
                return {
                    "choice": fb_choice,
                    "confidence": fb_conf,
                    "probabilities": fb_probs,
                    "distribution": fb_probs,
                    "mode": "deterministic_fallback",
                }
            probs = res.get("probabilities", {})
            dist = probs if probs else res.get("distribution", {})
            return {
                "choice": res.get("choice", "OUT_OF_SCOPE"),
                "confidence": res.get("confidence", 0.0),
                "probabilities": probs if isinstance(probs, dict) else {},
                "distribution": dist if isinstance(dist, dict) else {},
                "mode": res.get("mode", "deterministic_fallback"),
            }

        # Fast-path deterministic keyword check
        matched = self._match_deterministic_intent(text_lower)
        if matched is not None:
            det_choice, det_conf = matched
            det_probs = self._build_peaked_distribution(det_choice, det_conf, self.CANONICAL_INTENTS)
            return {
                "choice": det_choice,
                "confidence": det_conf,
                "probabilities": det_probs,
                "distribution": det_probs,
                "mode": "deterministic_gate" if not use_system1_llm else "deterministic_fallback",
            }

        if self.decider is not None:
            decide_kwargs = {"http_post": http_post} if http_post is not None else {}
            res = self.decider.decide(
                state=f"User Legal/Compliance Query: {query}",
                question="Which authority domain governs this query?",
                choices=choices,
                **decide_kwargs,
            )
            probs = res.get("probabilities", {})
            dist = probs if probs else res.get("distribution", {})
            return {
                "choice": res.get("choice", "OUT_OF_SCOPE"),
                "confidence": res.get("confidence", 0.0),
                "probabilities": probs if isinstance(probs, dict) else {},
                "distribution": dist if isinstance(dist, dict) else {},
                "mode": res.get("mode", "deterministic_fallback"),
            }

        fallback_probs = self._build_peaked_distribution("OUT_OF_SCOPE", 0.5, self.CANONICAL_INTENTS)
        return {
            "choice": "OUT_OF_SCOPE",
            "confidence": 0.5,
            "probabilities": fallback_probs,
            "distribution": fallback_probs,
            "mode": "deterministic_fallback" if use_system1_llm else "fallback",
        }

    def classify_legal_intake_system_one(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        timeout_s: float = 15.0,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Execute a single-pass `/v1/systemone` legal intake classification (`0` output tokens)
        evaluating `domain_intent`, `preemption_signal`, and `requires_municipal_ordinance`.
        Strictly validates returned probabilities and degrades cleanly to deterministic fallback.
        """
        t0 = time.perf_counter()
        safe_query = str(query or "")[: self.MAX_REGEX_INPUT_CHARS]

        is_offline = (
            system_one is None
            or os.environ.get("MOCK_LLM_FORCE_DETERMINISTIC") == "1"
            or (http_post is None and os.environ.get("CI") == "true")
            or (http_post is None and os.environ.get("MOCK_LLM") == "1")
        )
        if is_offline:
            return self._deterministic_legal_intake(safe_query, context=context, start_time=t0)

        resolved_endpoint = self._resolve_system_one_endpoint(endpoint)
        resolved_model = self._resolve_system_one_model(model)
        state_str = (
            f"User Legal/Compliance Query: {safe_query}\nStructured Context: {context}"
            if (isinstance(context, dict) and context)
            else f"User Legal/Compliance Query: {safe_query}"
        )
        questions: Dict[str, Dict[str, Any]] = {
            "domain_intent": {
                "type": "choice",
                "instructions": "Which canonical legal or commercial authority domain governs this query?",
                "criteria": dict(self.DOMAIN_INTENT_CRITERIA),
            },
            "preemption_signal": {
                "type": "choice",
                "instructions": "Which statutory preemption or housing regulation regime applies to this query?",
                "criteria": dict(self.PREEMPTION_SIGNAL_CRITERIA),
            },
            "requires_municipal_ordinance": {
                "type": "noul",
                "instructions": self.REQUIRES_MUNICIPAL_ORDINANCE_INSTRUCTIONS,
            },
        }

        try:
            res = system_one(
                state=state_str,
                questions=questions,
                model=resolved_model,
                endpoint=resolved_endpoint,
                timeout_s=timeout_s,
                http_post=http_post,
            )
            if not isinstance(res, dict) or not isinstance(res.get("answers"), dict):
                raise ValueError("System One response missing answers dictionary")

            answers = res["answers"]
            domain_parsed = self._validate_choice_answer(answers.get("domain_intent"), self.CANONICAL_INTENTS)
            preemption_parsed = self._validate_choice_answer(answers.get("preemption_signal"), self.PREEMPTION_SIGNALS)
            rmo_prob = self._validate_noul_answer(answers.get("requires_municipal_ordinance"))

            usage_raw = res.get("usage")
            if usage_raw is not None and not isinstance(usage_raw, dict):
                raise ValueError("System One usage field must be a dict")
            usage_dict = usage_raw or {}
            in_tok = usage_dict.get("input_tokens", 0)
            out_tok = usage_dict.get("output_tokens", 0)
            if (
                isinstance(in_tok, bool)
                or not isinstance(in_tok, (int, float))
                or isinstance(out_tok, bool)
                or not isinstance(out_tok, (int, float))
                or int(in_tok) < 0
                or int(out_tok) != 0
            ):
                raise ValueError("System One usage tokens invalid or non-zero output_tokens")

            return {
                "ok": True,
                "mode": "systemone",
                "model": str(res.get("model") or resolved_model),
                "domain_intent": domain_parsed["choice"],
                "domain_confidence": domain_parsed["confidence"],
                "domain_probabilities": domain_parsed["probabilities"],
                "choice": domain_parsed["choice"],
                "confidence": domain_parsed["confidence"],
                "probabilities": domain_parsed["probabilities"],
                "preemption_signal": preemption_parsed["choice"],
                "preemption_confidence": preemption_parsed["confidence"],
                "preemption_probabilities": preemption_parsed["probabilities"],
                "requires_municipal_ordinance_prob": rmo_prob,
                "requires_municipal_ordinance": rmo_prob >= 0.5,
                "usage": {
                    "input_tokens": int(in_tok),
                    "output_tokens": int(out_tok),
                },
                "latency_ms": float(res.get("latency_ms", round((time.perf_counter() - t0) * 1000, 2))),
            }
        except Exception:
            return self._deterministic_legal_intake(safe_query, context=context, start_time=t0)

    def decide_pack_routing(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        min_confidence: float = 0.85,
        use_system1_llm: bool = False,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        timeout_s: float = 15.0,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Combine System 1 calibrated intake classification with deterministic PackBinder refusal gates.
        Never overrides multi-city ambiguity, missing-municipality tenancy refusal, coverage exclusions,
        or temporal effective/sunset bounds.
        """
        if use_system1_llm:
            intake = self.classify_legal_intake_system_one(
                query,
                context=context,
                endpoint=endpoint,
                model=model,
                timeout_s=timeout_s,
                http_post=http_post,
            )
            intent_choice = intake["domain_intent"]
            intent_conf = intake["domain_confidence"]
            domain_probs = intake["domain_probabilities"]
            decision_mode = intake["mode"]
            preemp_signal = intake["preemption_signal"]
            preemp_conf = intake["preemption_confidence"]
            preemp_probs = intake["preemption_probabilities"]
            rmo_prob = intake["requires_municipal_ordinance_prob"]
        else:
            intent_res = self.classify_query_intent(query, use_system1_llm=False)
            intent_choice = intent_res["choice"]
            intent_conf = intent_res["confidence"]
            domain_probs = intent_res.get("probabilities", {})
            decision_mode = intent_res.get("mode", "deterministic_gate")
            text_lower = str(query or "")[: self.MAX_REGEX_INPUT_CHARS].lower()
            preemp_signal, preemp_conf, preemp_probs, rmo_prob = self._deterministic_preemption_and_ordinance(
                text_lower, intent_choice, context=context
            )

        binding = self.bind(query, context=context)

        # Deterministic refusal gates (`REFUSED_AMBIGUOUS`, coverage-contract `REFUSED_OUT_OF_SCOPE`
        # where primary_pack_id is populated, and `REFUSED_STALE_OR_PRE_EFFECTIVE`) are strictly inviolable.
        if (
            use_system1_llm
            and binding.status == "REFUSED_OUT_OF_SCOPE"
            and binding.primary_pack_id is None
            and binding.entities is not None
            and not binding.entities.municipality
            and not binding.entities.domain
        ):
            if intent_choice == "TENANCY":
                binding = PackBindingResult(
                    status="REFUSED_AMBIGUOUS",
                    refusal_reason=(
                        "Tenancy inquiry detected without governing municipality specified. "
                        "Under California law, municipal ordinances (SF Chapter 37, Oakland OMC 8.22, LA LAMC 151) "
                        "substantially conflict. Please specify the city where the real property is located."
                    ),
                    entities=binding.entities,
                )
            elif (
                intent_choice in self.INTENT_TO_DOMAIN
                and intent_conf >= min_confidence
                and rmo_prob < 0.85
            ):
                enriched_ctx = dict(context or {})
                enriched_ctx["domain"] = self.INTENT_TO_DOMAIN[intent_choice]
                binding = self.bind(query, context=enriched_ctx)

        binding.system1_intent = intent_choice
        binding.system1_confidence = intent_conf
        binding.preemption_signal = preemp_signal
        binding.requires_municipal_ordinance_prob = rmo_prob

        is_confident = binding.status == "BOUND" and intent_conf >= min_confidence
        return {
            "status": binding.status,
            "confident_route": is_confident,
            "intent": intent_choice,
            "confidence": intent_conf,
            "probabilities": domain_probs,
            "preemption_signal": preemp_signal,
            "preemption_confidence": preemp_conf,
            "preemption_probabilities": preemp_probs,
            "requires_municipal_ordinance_prob": rmo_prob,
            "decision_mode": decision_mode,
            "primary_pack_id": binding.primary_pack_id,
            "join_plan": binding.join_plan,
            "refusal_reason": binding.refusal_reason,
            "binding": binding,
        }

    def extract_entities(self, query: str, context: Optional[Dict[str, Any]] = None) -> JurisdictionEntities:
        entities = JurisdictionEntities(raw_query=query)
        context = context or {}

        # 1. Override from structured context if explicitly supplied
        if context.get("state"):
            entities.state = context["state"]
        if context.get("municipality"):
            entities.municipality = context["municipality"]
        if context.get("as_of_date"):
            entities.as_of_date = context["as_of_date"]
        if context.get("domain"):
            entities.domain = context["domain"]

        # 2. Extract municipality if not in context
        text_lower = query[: self.MAX_REGEX_INPUT_CHARS].lower()
        matched_munis: List[Tuple[str, float]] = []

        for muni, patterns in self.COMPILED_MUNICIPALITY_PATTERNS.items():
            for p in patterns:
                if self._safe_regex_search(p, text_lower):
                    matched_munis.append((muni, 0.9))
                    break

        if len(matched_munis) == 1:
            entities.municipality = matched_munis[0][0]
            entities.state = "CA"
            entities.confidence = 0.95
        elif len(matched_munis) > 1:
            # Ambiguous: multiple municipalities detected!
            entities.confidence = 0.3
            entities.municipality = None  # Force refusal due to multi-city conflict
        else:
            # Check domain patterns
            for domain, patterns in self.COMPILED_DOMAIN_PATTERNS.items():
                for p in patterns:
                    if self._safe_regex_search(p, text_lower):
                        entities.domain = domain
                        entities.confidence = 0.90
                        break

        # 3. Extract as-of date
        if not entities.as_of_date:
            for dp in self.COMPILED_DATE_PATTERNS:
                m = self._safe_regex_search(dp, query)
                if m:
                    raw_date = m.group(1)
                    parsed = self._normalize_date(raw_date)
                    if parsed:
                        entities.as_of_date = parsed
                        break

        if not entities.as_of_date:
            # Default to current session date
            entities.as_of_date = datetime.now().strftime("%Y-%m-%d")

        return entities

    def bind(self, query: str, context: Optional[Dict[str, Any]] = None) -> PackBindingResult:
        entities = self.extract_entities(query, context)

        # 1. Check for ambiguous cross-city queries
        text_lower = query[: self.MAX_REGEX_INPUT_CHARS].lower()
        active_cities = [
            m
            for m, pats in self.COMPILED_MUNICIPALITY_PATTERNS.items()
            if any(self._safe_regex_search(p, text_lower) for p in pats)
        ]
        if len(active_cities) > 1:
            return PackBindingResult(
                status="REFUSED_AMBIGUOUS",
                refusal_reason=(
                    f"Ambiguous jurisdiction: query references multiple cities ({', '.join(active_cities)}). "
                    "Refusing automatic binding to prevent cross-city vector bleed. Specify target municipality."
                ),
                entities=entities,
            )

        # 2. Check for missing jurisdiction in a tenancy question
        is_tenancy = any(k in text_lower for k in ["eviction", "rent increase", "tenant", "security deposit", "landlord", "lease"])
        if is_tenancy and not entities.municipality:
            return PackBindingResult(
                status="REFUSED_AMBIGUOUS",
                refusal_reason=(
                    "Tenancy inquiry detected without governing municipality specified. "
                    "Under California law, municipal ordinances (SF Chapter 37, Oakland OMC 8.22, LA LAMC 151) "
                    "substantially conflict. Please specify the city where the real property is located."
                ),
                entities=entities,
            )

        # 3. Match against registry
        candidates = []
        for pack in self.registry.all_packs():
            if entities.municipality and pack.get("municipality") == entities.municipality:
                candidates.append(pack)
            elif entities.domain and pack.get("domain") == entities.domain:
                candidates.append(pack)

        if not candidates:
            return PackBindingResult(
                status="REFUSED_OUT_OF_SCOPE",
                refusal_reason=f"No authoritative pack found in registry for municipality='{entities.municipality}', domain='{entities.domain}'.",
                entities=entities,
            )

        primary_pack = candidates[0]

        # 4. Check coverage exclusions
        coverage = primary_pack.get("coverage", {})
        uncovered = coverage.get("known_uncovered_topics", [])
        for topic in uncovered:
            # If the user is asking about an uncovered topic, fail closed immediately
            topic_words = topic.lower().split()
            if any(w in text_lower for w in topic_words if len(w) > 4):
                if re.search(r"\b" + re.escape(topic.lower()) + r"\b", text_lower) or any(w in text_lower for w in ["commercial", "mobile home", "vacation rental", "ifrs"]):
                    return PackBindingResult(
                        status="REFUSED_OUT_OF_SCOPE",
                        primary_pack_id=primary_pack["pack_id"],
                        refusal_reason=f"Topic '{topic}' is explicitly excluded by coverage contract in {primary_pack['pack_id']}.",
                        entities=entities,
                    )

        # 5. Temporal check
        effective_from = primary_pack.get("effective_from")
        effective_to = primary_pack.get("effective_to")
        as_of = entities.as_of_date or datetime.now().strftime("%Y-%m-%d")

        if effective_from and as_of < effective_from:
            return PackBindingResult(
                status="REFUSED_STALE_OR_PRE_EFFECTIVE",
                primary_pack_id=primary_pack["pack_id"],
                refusal_reason=(
                    f"Query as_of_date ({as_of}) predates pack effective date ({effective_from}). "
                    "Historical ordinances prior to this enactment date must be bound to a historical pack."
                ),
                entities=entities,
            )

        if effective_to and as_of > effective_to:
            return PackBindingResult(
                status="REFUSED_STALE_OR_PRE_EFFECTIVE",
                primary_pack_id=primary_pack["pack_id"],
                refusal_reason=(
                    f"Query as_of_date ({as_of}) exceeds pack sunset date ({effective_to}). "
                    "Pack has been superseded by a newer edition."
                ),
                entities=entities,
            )

        # 6. Assemble Join Plan
        join_plan = [primary_pack["pack_id"]]
        if primary_pack.get("municipality"):
            # Include statewide floors and ceilings
            join_plan.extend([
                "HARMONIZED_FLOOR: Cal. Civ. Code § 1946.2 (State Just Cause)",
                "HARMONIZED_FLOOR: Cal. Civ. Code § 1950.5 (AB 12 Security Deposit)",
                "OCCUPYING_CEILING: Cal. Civ. Code § 1954.52 (Costa-Hawkins Statewide Preemption)"
            ])

        return PackBindingResult(
            status="BOUND",
            primary_pack_id=primary_pack["pack_id"],
            resolved_edition=primary_pack.get("edition", "Current"),
            as_of_date=as_of,
            join_plan=join_plan,
            entities=entities,
        )

    def _normalize_date(self, raw: str) -> Optional[str]:
        # Simple ISO date extractor or year converter
        if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
            return raw
        if re.match(r"^\d{4}$", raw):
            return f"{raw}-01-01"
        return None
