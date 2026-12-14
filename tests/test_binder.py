"""
Tests for PackBinder: entity extraction, registry resolution, refusal gating, join plan assembly.
"""

import os
import pytest
from src.binder import PackBinder, PackRegistry
from src.validator import RagPackValidator


@pytest.fixture
def binder():
    registry = PackRegistry()
    packs_dir = os.path.join(os.path.dirname(__file__), "..", "packs")
    import glob
    for p in glob.glob(os.path.join(packs_dir, "**", "*.yaml"), recursive=True):
        pack = RagPackValidator.load(p)
        registry.register(pack.raw_dict)
    return PackBinder(registry)


def test_in_scope_oakland_binding(binder):
    res = binder.bind("What are the landlord owner move in rules in Oakland, CA?")
    assert res.status == "BOUND"
    assert res.primary_pack_id == "ca_oakland_pack_v1"
    assert "ca_oakland_pack_v1" in res.join_plan[0]
    assert any("HARMONIZED_FLOOR" in j for j in res.join_plan)


def test_in_scope_berkeley_binding(binder):
    res = binder.bind("Under the Berkeley Municipal Code, what are the owner move in eviction rules?")
    assert res.status == "BOUND"
    assert res.primary_pack_id == "ca_berkeley_pack_v1"
    assert "ca_berkeley_pack_v1" in res.join_plan[0]
    assert any("HARMONIZED_FLOOR" in j for j in res.join_plan)


def test_in_scope_santa_monica_binding(binder):
    res = binder.bind("Under Santa Monica Rent Control, what is the owner move in ownership floor?")
    assert res.status == "BOUND"
    assert res.primary_pack_id == "ca_santa_monica_pack_v1"
    assert "ca_santa_monica_pack_v1" in res.join_plan[0]
    assert any("HARMONIZED_FLOOR" in j for j in res.join_plan)


def test_in_scope_san_jose_binding(binder):
    res = binder.bind("What are the San Jose Tenant Protection Ordinance just cause eviction rules?")
    assert res.status == "BOUND"
    assert res.primary_pack_id == "ca_san_jose_pack_v1"
    assert "ca_san_jose_pack_v1" in res.join_plan[0]
    assert any("HARMONIZED_FLOOR" in j for j in res.join_plan)


def test_cross_city_trap_refusal(binder):
    # Mentioning two conflicting cities must trigger REFUSED_AMBIGUOUS
    res = binder.bind("Can an owner move-in in Los Angeles use the 36-month San Francisco rule?")
    assert res.status == "REFUSED_AMBIGUOUS"
    assert "Ambiguous jurisdiction" in res.refusal_reason


def test_missing_jurisdiction_refusal(binder):
    # Asking a tenancy question without specifying city must trigger REFUSED_AMBIGUOUS
    res = binder.bind("Can my landlord evict me without notice for a material breach?")
    assert res.status == "REFUSED_AMBIGUOUS"
    assert "Tenancy inquiry detected without governing municipality" in res.refusal_reason


def test_out_of_coverage_refusal(binder):
    # Asking about commercial lease in Oakland must fail closed based on known_uncovered_topics
    res = binder.bind("How do I evict a commercial lease tenant in Oakland?")
    assert res.status == "REFUSED_OUT_OF_SCOPE"
    assert "explicitly excluded" in res.refusal_reason


def test_as_of_historical_date_refusal(binder):
    # Asking for a 2022 legal opinion on a 2024 pack must fail closed
    res = binder.bind("What was the security deposit cap in Oakland as of 2022-01-01?", context={"as_of_date": "2022-01-01"})
    assert res.status == "REFUSED_STALE_OR_PRE_EFFECTIVE"
    assert "predates pack effective date" in res.refusal_reason


def test_system1_intent_and_routing_preserves_refusals(binder):
    # 1. Valid Oakland tenancy query routes with high confidence
    route_ok = binder.decide_pack_routing("What are the landlord owner move in rules in Oakland, CA?")
    assert route_ok["status"] == "BOUND"
    assert route_ok["confident_route"] is True
    assert route_ok["intent"] == "TENANCY"
    assert route_ok["confidence"] >= 0.85
    assert route_ok["primary_pack_id"] == "ca_oakland_pack_v1"

    # 2. Cross-city query is still strictly refused even with TENANCY intent
    route_ambig = binder.decide_pack_routing("Can an owner move-in in Los Angeles use the 36-month San Francisco rule?")
    assert route_ambig["status"] == "REFUSED_AMBIGUOUS"
    assert route_ambig["confident_route"] is False
    assert route_ambig["intent"] == "TENANCY"

    # 3. Financial accounting query classifies as FINANCIAL_ACCOUNTING
    intent_fin = binder.classify_query_intent("How are performance obligations recognized under ASC 606?")
    assert intent_fin["choice"] == "FINANCIAL_ACCOUNTING"
    assert intent_fin["confidence"] >= 0.85


def test_cross_domain_binding_and_intent(binder):
    # 1. Criminal defense query binds to ca_criminal_defense_pack_v1
    bind_crim = binder.bind("Can evidence from a warrantless search be suppressed under Penal Code 1538.5?")
    assert bind_crim.status == "BOUND"
    assert bind_crim.primary_pack_id == "ca_criminal_defense_pack_v1"
    intent_crim = binder.classify_query_intent("Penal Code 1538.5 suppression motion")
    assert intent_crim["choice"] == "CRIMINAL_DEFENSE"

    # 2. Commercial contracts query binds to ca_commercial_contracts_pack_v1
    bind_comm = binder.bind("Are non-compete agreements void under California Business and Professions Code 16600?")
    assert bind_comm.status == "BOUND"
    assert bind_comm.primary_pack_id == "ca_commercial_contracts_pack_v1"
    intent_comm = binder.classify_query_intent("Non-compete clause in business sale agreement under 16600")
    assert intent_comm["choice"] == "COMMERCIAL_CONTRACTS"

    # 3. Employment law query binds to ca_employment_labor_pack_v1
    bind_emp = binder.bind("What are the statutory penalties under Labor Code 226 for inaccurate paystub wage statements?")
    assert bind_emp.status == "BOUND"
    assert bind_emp.primary_pack_id == "ca_employment_labor_pack_v1"
    intent_emp = binder.classify_query_intent("Labor Code 226 itemized wage statement violation")
    assert intent_emp["choice"] == "EMPLOYMENT_LABOR"

    # 4. Intellectual property query binds to ca_intellectual_property_pack_v1
    bind_ip = binder.bind("What are the pre-discovery trade secret identification rules under CCP 2019.210 and CUTSA 3426?")
    assert bind_ip.status == "BOUND"
    assert bind_ip.primary_pack_id == "ca_intellectual_property_pack_v1"
    intent_ip = binder.classify_query_intent("CUTSA trade secret misappropriation under 3426 and invention assignment 2870")
    assert intent_ip["choice"] == "INTELLECTUAL_PROPERTY"

    # 5. Consumer privacy query binds to ca_consumer_privacy_pack_v1
    bind_priv = binder.bind("Can a consumer request personal information deletion under CCPA CPRA 1798.100 and CLRA 1750?")
    assert bind_priv.status == "BOUND"
    assert bind_priv.primary_pack_id == "ca_consumer_privacy_pack_v1"
    intent_priv = binder.classify_query_intent("CCPA opt-out of sale or sharing under 1798.120 and ARL 17602")
    assert intent_priv["choice"] == "CONSUMER_PRIVACY"

    # 6. Tort & civil liability query binds to ca_tort_liability_pack_v1
    bind_tort = binder.bind("What is the Proposition 51 several liability rule for non-economic damages under 1431.2 and Rowland v. Christian?")
    assert bind_tort.status == "BOUND"
    assert bind_tort.primary_pack_id == "ca_tort_liability_pack_v1"
    intent_tort = binder.classify_query_intent("Government Claims Act 911.2 presentation and punitive damages 3294")
    assert intent_tort["choice"] == "TORT_LIABILITY"

    # 7. Corporate governance & securities query binds to ca_corporate_governance_pack_v1
    bind_corp = binder.bind("Does Corporations Code 2115 apply to quasi-California corporations and shareholder inspection under 1601?")
    assert bind_corp.status == "BOUND"
    assert bind_corp.primary_pack_id == "ca_corporate_governance_pack_v1"
    intent_corp = binder.classify_query_intent("RULLCA LLC fiduciary duties 17704.09 and securities rescission 25501")
    assert intent_corp["choice"] == "CORPORATE_GOVERNANCE"


def test_pack_binder_regex_redos_benchmark(binder):
    import re
    import time

    # Ensure no unbounded quantifiers remain in pattern definitions
    all_raw_patterns = (
        [p for pats in PackBinder.MUNICIPALITY_PATTERNS.values() for p in pats]
        + [p for pats in PackBinder.DOMAIN_PATTERNS.values() for p in pats]
        + list(PackBinder.DATE_PATTERNS)
    )
    for raw in all_raw_patterns:
        assert r"\w*" not in raw
        assert r"\s*" not in raw
        assert r"[A-Za-z]+" not in raw

    # Generate worst-case 8KB adversarial inputs targeting near-miss prefixes
    adversarial_inputs = [
        "determinate sentenc" + ("x" * 8192) + "!",
        "effective " + ("January " * 1024) + "!",
        "clause " + (" " * 4096) + ("9" * 4096) + "!",
        "asc" + (" " * 8192) + "999",
    ]

    compiled_all = (
        [p for pats in PackBinder.COMPILED_MUNICIPALITY_PATTERNS.values() for p in pats]
        + [p for pats in PackBinder.COMPILED_DOMAIN_PATTERNS.values() for p in pats]
        + list(PackBinder.COMPILED_DATE_PATTERNS)
    )

    for adv in adversarial_inputs:
        start_ns = time.perf_counter_ns()
        for pat in compiled_all:
            PackBinder._safe_regex_search(pat, adv)
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        assert elapsed_ms < 100.0, f"Adversarial regex sweep took {elapsed_ms:.2f}ms (> 100ms ceiling)"

        t0 = time.perf_counter_ns()
        binder.extract_entities(adv)
        binder.classify_query_intent(adv)
        op_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        assert op_ms < 100.0, f"Binder entity/intent extraction took {op_ms:.2f}ms (> 100ms ceiling)"


def test_classify_query_intent_system1_probabilities_and_distribution(binder, monkeypatch):
    calls = []

    def mock_http_post(url, payload, timeout_s):
        calls.append((url, payload, timeout_s))
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "decision": {
                    "choice": "EMPLOYMENT_LABOR",
                    "probabilities": {
                        "EMPLOYMENT_LABOR": 0.93,
                        "COMMERCIAL_CONTRACTS": 0.05,
                        "OUT_OF_SCOPE": 0.02,
                    },
                }
            },
            "usage": {"input_tokens": 94, "output_tokens": 0},
        }

    monkeypatch.delenv("SYSTEM_ONE_URL", raising=False)
    monkeypatch.setenv("LLAMA_FIRST_CHAIR_URL", "http://127.0.0.1:18080")
    monkeypatch.setenv("SYSTEM_ONE_MODEL", "vllm-d3:q4_k_m")

    res = binder.classify_query_intent(
        "Can an employer require off-the-clock uniform maintenance without pay?",
        use_system1_llm=True,
        http_post=mock_http_post,
    )
    assert len(calls) == 1
    assert calls[0][0] == "http://127.0.0.1:18080/v1/systemone"
    assert calls[0][1]["model"] == "vllm-d3:q4_k_m"
    assert res["mode"] == "systemone"
    assert res["choice"] == "EMPLOYMENT_LABOR"
    assert res["confidence"] == 0.93
    assert res["probabilities"]["EMPLOYMENT_LABOR"] == 0.93
    assert res["distribution"] == res["probabilities"]
    assert len(res["probabilities"]) == 12


def test_classify_legal_intake_system_one_single_pass(binder):
    calls = []

    def mock_costa_hawkins_post(url, payload, timeout_s):
        calls.append((url, payload, timeout_s))
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "domain_intent": {
                    "choice": "TENANCY",
                    "probabilities": {
                        "TENANCY": 0.97,
                        "COMMERCIAL_CONTRACTS": 0.02,
                        "OUT_OF_SCOPE": 0.01,
                    },
                },
                "preemption_signal": {
                    "choice": "costa_hawkins_exempt_unit",
                    "probabilities": {
                        "costa_hawkins_exempt_unit": 1.04,  # slightly >1.0 float rounding -> clamped to 1.0
                        "municipal_rent_control": -0.02,    # slightly <0.0 -> clamped to 0.0
                    },
                },
                "requires_municipal_ordinance": {
                    "noul": 0.89,
                },
            },
            "usage": {"input_tokens": 182, "output_tokens": 0},
        }

    res = binder.classify_legal_intake_system_one(
        "Is a single-family home built in 2004 in Oakland exempt from local rent increase caps?",
        context={"municipality": "Oakland", "state": "CA"},
        endpoint="http://127.0.0.1:18080",
        http_post=mock_costa_hawkins_post,
    )

    # Verify single forward pass over all 3 typed questions with 0 output tokens
    assert len(calls) == 1
    url, payload, _ = calls[0]
    assert url == "http://127.0.0.1:18080/v1/systemone"
    assert set(payload["questions"].keys()) == {
        "domain_intent",
        "preemption_signal",
        "requires_municipal_ordinance",
    }
    assert payload["questions"]["domain_intent"]["type"] == "choice"
    assert set(payload["questions"]["domain_intent"]["criteria"].keys()) == set(PackBinder.CANONICAL_INTENTS)
    assert len(payload["questions"]["domain_intent"]["criteria"]) == 12
    assert payload["questions"]["preemption_signal"]["type"] == "choice"
    assert set(payload["questions"]["preemption_signal"]["criteria"].keys()) == {
        "costa_hawkins_exempt_unit",
        "owner_move_in",
        "ellis_act_withdrawal",
        "statewide_ab1482",
        "municipal_rent_control",
        "non_tenancy",
    }
    assert payload["questions"]["requires_municipal_ordinance"] == {
        "type": "noul",
        "instructions": (
            "Does answering this legal query require binding a specific city/municipal ordinance "
            "(such as SF, Oakland, Berkeley, LA, Santa Monica, or San Jose) rather than statewide statute alone?"
        ),
    }

    assert res["ok"] is True
    assert res["mode"] == "systemone"
    assert res["domain_intent"] == "TENANCY"
    assert res["domain_confidence"] == 0.97
    assert res["domain_probabilities"]["TENANCY"] == 0.97
    assert len(res["domain_probabilities"]) == 12
    assert res["preemption_signal"] == "costa_hawkins_exempt_unit"
    assert res["preemption_confidence"] == 1.0
    assert res["preemption_probabilities"]["costa_hawkins_exempt_unit"] == 1.0
    assert res["preemption_probabilities"]["municipal_rent_control"] == 0.0
    assert res["requires_municipal_ordinance_prob"] == 0.89
    assert res["requires_municipal_ordinance"] is True
    assert res["usage"] == {"input_tokens": 182, "output_tokens": 0}

    # Verify OMI preemption signal in a single pass
    def mock_omi_post(u, p, t):
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "domain_intent": {"choice": "TENANCY", "probabilities": {"TENANCY": 0.98}},
                "preemption_signal": {"choice": "owner_move_in", "probabilities": {"owner_move_in": 0.95}},
                "requires_municipal_ordinance": {"noul": 0.96},
            },
            "usage": {"input_tokens": 160, "output_tokens": 0},
        }

    omi_res = binder.classify_legal_intake_system_one(
        "What ownership percentage is required for an OMI eviction in Berkeley?",
        http_post=mock_omi_post,
    )
    assert omi_res["mode"] == "systemone"
    assert omi_res["preemption_signal"] == "owner_move_in"
    assert omi_res["preemption_confidence"] == 0.95
    assert omi_res["requires_municipal_ordinance_prob"] == 0.96
    assert omi_res["usage"]["output_tokens"] == 0


def test_classify_legal_intake_system_one_malformed_rejection_and_offline_fallback(binder, monkeypatch):
    import src.binder as binder_mod

    valid_domain = {"choice": "TENANCY", "probabilities": {"TENANCY": 0.95}}
    valid_preemp = {"choice": "owner_move_in", "probabilities": {"owner_move_in": 0.91}}
    valid_noul = {"noul": 0.88}

    malformed_payloads = [
        # 1. Boolean in choice probabilities (must reject bool masquerading as int)
        {
            "answers": {
                "domain_intent": {"choice": "TENANCY", "probabilities": {"TENANCY": True}},
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": valid_noul,
            }
        },
        # 2. Boolean in noul answer
        {
            "answers": {
                "domain_intent": valid_domain,
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": {"noul": False},
            }
        },
        # 3. NaN probability
        {
            "answers": {
                "domain_intent": {"choice": "TENANCY", "probabilities": {"TENANCY": float("nan")}},
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": valid_noul,
            }
        },
        # 4. Out-of-set domain choice
        {
            "answers": {
                "domain_intent": {"choice": "FEDERAL_ADMIRALTY", "probabilities": {"FEDERAL_ADMIRALTY": 0.9}},
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": valid_noul,
            }
        },
        # 5. Out-of-set preemption probability key
        {
            "answers": {
                "domain_intent": valid_domain,
                "preemption_signal": {
                    "choice": "owner_move_in",
                    "probabilities": {"owner_move_in": 0.8, "invented_signal": 0.2},
                },
                "requires_municipal_ordinance": valid_noul,
            }
        },
        # 6. Non-dict probabilities / missing noul
        {
            "answers": {
                "domain_intent": {"choice": "TENANCY", "probabilities": [0.9, 0.1]},
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": "yes",
            }
        },
        # 7. Non-zero output_tokens violation
        {
            "answers": {
                "domain_intent": valid_domain,
                "preemption_signal": valid_preemp,
                "requires_municipal_ordinance": valid_noul,
            },
            "usage": {"input_tokens": 100, "output_tokens": 12},
        },
    ]

    query = "Is my post-1995 single-family home in Oakland exempt under Costa-Hawkins 1954.52?"
    for bad in malformed_payloads:
        res = binder.classify_legal_intake_system_one(query, http_post=lambda u, p, t, b=bad: b)
        assert res["mode"] == "deterministic_fallback"
        assert res["domain_intent"] == "TENANCY"
        assert res["preemption_signal"] == "costa_hawkins_exempt_unit"
        assert res["usage"]["output_tokens"] == 0

    # Endpoint exception degrades cleanly
    def raising_post(u, p, t):
        raise ConnectionError("System-1 endpoint unreachable")

    err_res = binder.classify_legal_intake_system_one(query, http_post=raising_post)
    assert err_res["mode"] == "deterministic_fallback"
    assert err_res["domain_intent"] == "TENANCY"

    # CI=true without http_post bypasses network and degrades cleanly
    monkeypatch.setenv("CI", "true")
    ci_res = binder.classify_legal_intake_system_one(query)
    assert ci_res["mode"] == "deterministic_fallback"
    assert ci_res["domain_intent"] == "TENANCY"

    # system_one unavailable (ImportError fallback = None) degrades cleanly
    monkeypatch.setenv("CI", "false")
    monkeypatch.setattr(binder_mod, "system_one", None)
    no_lib_res = binder.classify_legal_intake_system_one(query, http_post=lambda u, p, t: {})
    assert no_lib_res["mode"] == "deterministic_fallback"
    assert no_lib_res["domain_intent"] == "TENANCY"


def test_decide_pack_routing_system1_never_overrides_deterministic_refusal_gates(binder):
    def high_conf_tenancy_post(url, payload, timeout_s):
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "domain_intent": {
                    "choice": "TENANCY",
                    "probabilities": {"TENANCY": 0.99, "OUT_OF_SCOPE": 0.01},
                },
                "preemption_signal": {
                    "choice": "owner_move_in",
                    "probabilities": {"owner_move_in": 0.99, "municipal_rent_control": 0.01},
                },
                "requires_municipal_ordinance": {"noul": 0.99},
            },
            "usage": {"input_tokens": 150, "output_tokens": 0},
        }

    # 1. Multi-city cross-trap MUST still refuse with REFUSED_AMBIGUOUS even at 0.99 System-1 confidence
    multi_city = binder.decide_pack_routing(
        "Can an owner move-in in Los Angeles use the 36-month San Francisco rule?",
        use_system1_llm=True,
        http_post=high_conf_tenancy_post,
    )
    assert multi_city["status"] == "REFUSED_AMBIGUOUS"
    assert multi_city["confident_route"] is False
    assert multi_city["confidence"] == 0.99
    assert multi_city["preemption_signal"] == "owner_move_in"
    assert multi_city["requires_municipal_ordinance_prob"] == 0.99
    assert "Ambiguous jurisdiction" in multi_city["refusal_reason"]

    # 2. Missing-municipality tenancy MUST still refuse with REFUSED_AMBIGUOUS even at 0.99 confidence
    missing_city = binder.decide_pack_routing(
        "Can my landlord evict me without notice for a material breach?",
        use_system1_llm=True,
        http_post=high_conf_tenancy_post,
    )
    assert missing_city["status"] == "REFUSED_AMBIGUOUS"
    assert missing_city["confident_route"] is False
    assert "without governing municipality" in missing_city["refusal_reason"]

    # Paraphrased missing-city tenancy (no literal 'eviction'/'landlord' keyword) ALSO refuses with REFUSED_AMBIGUOUS
    paraphrased_missing_city = binder.decide_pack_routing(
        "What relocation payment applies to an OMI on a residential duplex?",
        use_system1_llm=True,
        http_post=high_conf_tenancy_post,
    )
    assert paraphrased_missing_city["status"] == "REFUSED_AMBIGUOUS"
    assert paraphrased_missing_city["confident_route"] is False

    # 3. Coverage exclusions MUST still refuse with REFUSED_OUT_OF_SCOPE even if System-1 returns 0.99 confidence
    def high_conf_commercial_post(url, payload, timeout_s):
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "domain_intent": {
                    "choice": "COMMERCIAL_CONTRACTS",
                    "probabilities": {"COMMERCIAL_CONTRACTS": 0.99, "TENANCY": 0.01},
                },
                "preemption_signal": {
                    "choice": "non_tenancy",
                    "probabilities": {"non_tenancy": 0.99, "municipal_rent_control": 0.01},
                },
                "requires_municipal_ordinance": {"noul": 0.02},
            },
            "usage": {"input_tokens": 145, "output_tokens": 0},
        }

    excluded = binder.decide_pack_routing(
        "How do I evict a commercial lease tenant in Oakland?",
        use_system1_llm=True,
        http_post=high_conf_commercial_post,
    )
    assert excluded["status"] == "REFUSED_OUT_OF_SCOPE"
    assert excluded["confident_route"] is False
    assert "explicitly excluded" in excluded["refusal_reason"]

    # 4. Temporal pre-effective date MUST still refuse with REFUSED_STALE_OR_PRE_EFFECTIVE at 0.99 confidence
    stale = binder.decide_pack_routing(
        "What was the security deposit cap in Oakland as of 2022-01-01?",
        context={"as_of_date": "2022-01-01"},
        use_system1_llm=True,
        http_post=high_conf_tenancy_post,
    )
    assert stale["status"] == "REFUSED_STALE_OR_PRE_EFFECTIVE"
    assert stale["confident_route"] is False

    # 5. Valid in-scope query binds cleanly and surfaces preemption_signal + requires_municipal_ordinance_prob
    def high_conf_costa_post(url, payload, timeout_s):
        return {
            "model": "vllm-d3:q4_k_m",
            "answers": {
                "domain_intent": {"choice": "TENANCY", "probabilities": {"TENANCY": 0.98}},
                "preemption_signal": {
                    "choice": "costa_hawkins_exempt_unit",
                    "probabilities": {"costa_hawkins_exempt_unit": 0.94},
                },
                "requires_municipal_ordinance": {"noul": 0.91},
            },
            "usage": {"input_tokens": 152, "output_tokens": 0},
        }

    valid = binder.decide_pack_routing(
        "Does Costa-Hawkins exempt a single-family home in Oakland from OMC rent increase caps?",
        use_system1_llm=True,
        http_post=high_conf_costa_post,
    )
    assert valid["status"] == "BOUND"
    assert valid["confident_route"] is True
    assert valid["primary_pack_id"] == "ca_oakland_pack_v1"
    assert valid["decision_mode"] == "systemone"
    assert valid["preemption_signal"] == "costa_hawkins_exempt_unit"
    assert valid["requires_municipal_ordinance_prob"] == 0.91
    assert any("Costa-Hawkins" in j for j in valid["join_plan"])

