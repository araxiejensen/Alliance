from matching import match_client_to_clinicians, minimal_client_metadata


def sample_clinician(**overrides):
    base = {
        "clinician_id": "c1",
        "name": "Alex",
        "role": "Licensed",
        "legal_states": ["CA", "WA"],
        "formats": ["telehealth", "in-person", "both"],
        "modalities_offered": ["individual", "couples"],
        "languages": ["English"],
        "availability_blocks": ["weekday_evening", "weekend_morning"],
        "payment_options": ["insurance", "self-pay"],
        "focus_areas_top": ["anxiety/stress", "trauma/stressor", "low mood/depression"],
        "experience_tags": ["LGBTQ+ affirming", "faith transitions/religious trauma"],
        "acuity_comfort": "moderate",
        "risk_ipv": True,
        "risk_sud": True,
        "risk_psychosis": True,
        "structure": 7,
        "directness": 6,
        "pace": 6,
        "emotion_somatic_emphasis": 7,
        "homework_frequency": 7,
        "guidance_ratio": 6,
        "orientation_feel": "skills/tools",
        "spirituality_integration_stance": "integrate when relevant",
        "caseload_current": 10,
        "is_accepting_new_clients": True,
    }
    base.update(overrides)
    return base


def sample_client(**overrides):
    base = {
        "client_state": "CA",
        "format_preference": "telehealth",
        "availability_blocks": ["weekday_evening"],
        "language": "English",
        "modality_requested": "individual",
        "payment_pref": "insurance",
        "concerns": ["anxiety/stress", "trauma/stressor"],
        "intensity": 6,
        "urgency": "medium",
        "immediate_danger": False,
        "self_harm": "no",
        "flag_ipv": False,
        "flag_sud": False,
        "flag_psychosis": False,
        "structure_pref": 7,
        "directness_pref": 6,
        "pace_pref": 6,
        "emotion_somatic_pref": 7,
        "homework_preference": "yes",
        "guidance_ratio_pref": 6,
        "spirituality_preference": "if i bring it up",
        "orientation_feel_preference": "skills/tools",
        "experience_needs": [],
        "gender_preference": "none",
        "similar_background_importance": "not important",
        "hidden_q27": "B",
        "hidden_q28": "B",
        "hidden_q29": "B",
    }
    base.update(overrides)
    return base


def test_routes_to_triage_on_immediate_danger():
    result = match_client_to_clinicians(
        sample_client(immediate_danger=True),
        [sample_clinician()],
    )
    assert result["status"] == "routed_to_triage"
    assert result["ranked"] == []


def test_returns_ranked_matches_for_eligible_clinicians():
    result = match_client_to_clinicians(
        sample_client(),
        [sample_clinician(), sample_clinician(clinician_id="c2", name="Jordan", caseload_current=2)],
        top_n=2,
    )
    assert result["status"] == "new"
    assert len(result["ranked"]) == 2
    assert result["ranked"][0]["total_score"] >= result["ranked"][1]["total_score"]


def test_minimal_metadata_excludes_raw_answers_and_keeps_flags():
    client = sample_client()
    client["free_text_narrative"] = "should never persist"
    metadata = minimal_client_metadata(client)
    assert "free_text_narrative" not in metadata
    assert metadata["client_state"] == "CA"
    assert metadata["safety_routing_flags"]["immediate_danger"] is False
