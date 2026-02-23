import math
from typing import Any, Dict, List, Tuple

CONCERN_TAXONOMY = [
    "anxiety/stress",
    "low mood/depression",
    "trauma/stressor",
    "grief/loss",
    "relationship/couples",
    "parenting/family",
    "substance use",
    "OCD",
    "eating/body image",
    "chronic pain/somatic distress",
    "sleep",
    "life transition/identity change",
    "spiritual/religious harm",
    "anger/irritability",
    "other",
]

EXPERIENCE_TAGS = [
    "LGBTQ+ affirming",
    "Faith affirming",
    "faith transitions/religious trauma",
    "first-gen/immigrant dynamics",
    "neurodivergence-informed",
    "chronic pain/somatic distress",
    "cultural humility/minority stress",
    "couples specialization",
    "parenting specialization",
    "religious trauma/spiritual harm",
]

CLIENT_QUESTIONS = [
    "1. State client will be physically located in during sessions",
    "2. Format preference: in-person / telehealth / either",
    "3. Availability blocks/time windows",
    "4. Preferred language",
    "5. Modality requested: individual / couples / family / not sure",
    "6. Payment preference: insurance / self-pay / sliding scale / not sure",
    "7. Main reasons for therapy (pick up to 3)",
    "8. Intensity right now (0-10)",
    "9. Urgency: low / medium / high",
    "10. Immediate danger or unable to stay safe today?",
    "11. Past 30 days thoughts of self-harm: no / passive / with plan",
    "12. Past 30 days violence or unsafe at home",
    "13. Past 30 days psychosis-like experiences hard to reality-check",
    "14. Past 30 days substance intoxication/withdrawal concerns",
    "15. Structure preference (0-10)",
    "16. Directness/challenge preference (0-10)",
    "17. Pace preference (0-10)",
    "18. Emotion/somatic emphasis preference (0-10)",
    "19. Homework preference: no / maybe / yes",
    "20. Therapist talk ratio preference (0-10)",
    "21. Faith/spirituality integration preference",
    "22. Orientation feel preference: skills/tools / insight/meaning / balanced",
    "23. Experience needs (optional)",
    "24. Gender preference (optional)",
    "25. Similar background importance",
    "26. Goals for first 8-12 sessions (pick up to 2)",
    "27. Therapy role expectation (A/B/C/D/E)",
    "28. Change readiness (A/B/C/D)",
    "29. Safety vs challenge threshold (A/B/C/D)",
]

CLINICIAN_QUESTIONS = [
    "Clinician ID, name, role, accepting new clients",
    "Legal states, formats, modalities offered, languages",
    "Availability blocks, payment options, age range",
    "Exclusions/not appropriate populations",
    "Focus areas top (up to 8), acuity comfort",
    "Risk competence flags: suicide safety planning, IPV, SUD, psychosis-spectrum",
    "Trauma capability and methods",
    "Style sliders (0-10): structure, directness, pace, emotion/somatic emphasis, homework frequency, guidance ratio",
    "Orientation feel: skills/tools vs insight/meaning vs balanced",
    "Spirituality integration stance",
    "Experience tags",
    "Caseload current (optional)",
    "Last updated",
]


def _norm_list(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [s.strip() for s in str(value).split(",") if s.strip()]


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def acuity_from_intensity(intensity: int) -> str:
    if intensity <= 3:
        return "low"
    if intensity <= 7:
        return "moderate"
    return "high"


def _distance_acuity(a: str, b: str) -> int:
    order = {"low": 0, "moderate": 1, "high": 2}
    return abs(order.get(a, 1) - order.get(b, 1))


def _format_compatible(client_pref: str, clinician_formats: List[str]) -> bool:
    cf = {x.lower() for x in clinician_formats}
    cp = (client_pref or "either").lower()
    if cp == "either":
        return bool(cf)
    if cp in cf:
        return True
    if "both" in cf and cp in {"telehealth", "in-person"}:
        return True
    return False


def _modality_compatible(client_modality: str, clinician_modalities: List[str]) -> bool:
    modalities = {m.lower() for m in clinician_modalities}
    cm = (client_modality or "not sure").lower()
    if cm == "not sure":
        return "individual" in modalities or bool(modalities)
    return cm in modalities


def _payment_compatible(client_payment: str, clinician_payment: List[str]) -> bool:
    cp = (client_payment or "not sure").lower()
    options = {x.lower() for x in clinician_payment}
    if cp == "not sure":
        return True
    return cp in options


def _availability_overlap_count(client_blocks: List[str], clinician_blocks: List[str]) -> int:
    def _expand(values: List[str]) -> set:
        out = set()
        for value in values:
            token = str(value).strip().lower().replace("weekend_", "saturday_")
            if not token:
                continue
            token = token.replace(" ", "_")
            if token.startswith("weekday_"):
                part = token.split("_", 1)[1]
                for day in ["monday", "tuesday", "wednesday", "thursday", "friday"]:
                    out.add(f"{day}_{part}")
                continue
            out.add(token)
        return out

    return len(_expand(client_blocks) & _expand(clinician_blocks))


def _orientation_score(client_pref: str, clinician_orientation: str) -> float:
    c = (client_pref or "balanced").lower()
    k = (clinician_orientation or "balanced").lower()
    if c == k:
        return 15.0
    if c == "balanced":
        return 10.0
    return 0.0


def _spirituality_score(client_pref: str, clinician_stance: str) -> float:
    cp = (client_pref or "if i bring it up").lower()
    cs_raw = (clinician_stance or "client-led only").lower().strip()
    stance_aliases = {
        "client should lead": "client-led only",
        "client-led only": "client-led only",
        "i'd rather not talk spirituality or religion": "not discussing spirituality/religion",
        "not discussing spirituality/religion": "not discussing spirituality/religion",
        "happy to integrate spirituality": "happy to integrate spirituality",
        "integrate when relevant": "happy to integrate spirituality",
        "actively integrate when desired": "happy to integrate spirituality",
    }
    cs = stance_aliases.get(cs_raw, cs_raw)
    table = {
        "none": {
            "client-led only": 15,
            "happy to integrate spirituality": 10,
            "not discussing spirituality/religion": 10,
        },
        "if i bring it up": {
            "client-led only": 15,
            "happy to integrate spirituality": 15,
            "not discussing spirituality/religion": 5,
        },
        "actively include if relevant": {
            "happy to integrate spirituality": 15,
            "client-led only": 5,
            "not discussing spirituality/religion": 0,
        },
    }
    return float(table.get(cp, {}).get(cs, 5))


def _in_or_near(value: int, low: int, high: int) -> int:
    if low <= value <= high:
        return 10
    if low - 1 <= value <= high + 1:
        return 5
    return 0


def _hidden_q27_score(client_q27: str, clinician: Dict[str, Any]) -> int:
    choice = (client_q27 or "E").upper()
    orientation = (clinician.get("orientation_feel") or "balanced").lower()
    structure = _to_int(clinician.get("structure"), 5)
    guidance = _to_int(clinician.get("guidance_ratio"), 5)
    emotion = _to_int(clinician.get("emotion_somatic_emphasis"), 5)
    pace = _to_int(clinician.get("pace"), 5)

    if choice == "A":
        if orientation == "insight/meaning" and structure <= 4:
            return 10
        if orientation in {"balanced", "insight/meaning"}:
            return 5
        return 0
    if choice == "B":
        if orientation == "skills/tools" and structure >= 6:
            return 10
        if orientation in {"skills/tools", "balanced"}:
            return 5
        return 0
    if choice == "C":
        if emotion >= 7:
            return 10
        if emotion >= 5:
            return 5
        return 0
    if choice == "D":
        if structure >= 7 and guidance >= 7 and pace >= 7:
            return 10
        if (structure >= 6 and guidance >= 6) or pace >= 6:
            return 5
        return 0
    if choice == "E":
        return 10 if orientation == "balanced" else 5
    return 5


def _hidden_q28_score(client_q28: str, clinician: Dict[str, Any]) -> int:
    choice = (client_q28 or "D").upper()
    pace = _to_int(clinician.get("pace"), 5)
    directness = _to_int(clinician.get("directness"), 5)
    structure = _to_int(clinician.get("structure"), 5)
    if choice == "A":
        return _in_or_near(pace, 0, 3) if directness <= 6 else 5
    if choice == "B":
        return 10 if pace >= 7 and structure >= 7 else (5 if pace >= 6 and structure >= 6 else 0)
    if choice == "C":
        mid_score = _in_or_near(pace, 4, 6)
        if mid_score == 10 and structure in range(4, 7):
            return 10
        if mid_score >= 5:
            return 5
        return 0
    return 5


def _hidden_q29_score(client_q29: str, clinician: Dict[str, Any]) -> int:
    choice = (client_q29 or "D").upper()
    directness = _to_int(clinician.get("directness"), 5)
    if choice == "A":
        return _in_or_near(directness, 0, 3)
    if choice == "B":
        return _in_or_near(directness, 4, 6)
    if choice == "C":
        return _in_or_near(directness, 7, 10)
    return 5


def _identity_fit(client: Dict[str, Any], clinician: Dict[str, Any]) -> Tuple[float, int]:
    importance = (client.get("similar_background_importance") or "not important").lower()
    if importance == "very":
        max_points = 30
    elif importance == "somewhat":
        max_points = 15
    else:
        return 0.0, 0

    points = 0.0
    gender_pref = (client.get("gender_preference") or "none").lower()
    clinician_gender = (clinician.get("gender_identity") or "").lower()
    gender_cap = 10 if max_points == 30 else 5
    if gender_pref in {"none", "prefer not to say"}:
        points += gender_cap
    else:
        expected = gender_pref.replace("prefer ", "")
        if expected and expected in clinician_gender:
            points += gender_cap

    remaining = max_points - gender_cap
    requested = _norm_list(client.get("experience_needs"))
    clinician_tags = set(_norm_list(clinician.get("experience_tags")))
    tag_points = 0
    for tag in requested:
        if tag in clinician_tags:
            tag_points += 5
    points += min(remaining, tag_points)

    normalized = (points / max_points) * 100 if max_points else 0
    return normalized, max_points


def _component_style(client: Dict[str, Any], clinician: Dict[str, Any]) -> float:
    homework_map = {"no": 0, "maybe": 5, "yes": 10}
    client_homework = homework_map.get((client.get("homework_preference") or "maybe").lower(), 5)
    dimensions = [
        (client.get("structure_pref"), clinician.get("structure")),
        (client.get("directness_pref"), clinician.get("directness")),
        (client.get("pace_pref"), clinician.get("pace")),
        (client.get("emotion_somatic_pref"), clinician.get("emotion_somatic_emphasis")),
        (client_homework, clinician.get("homework_frequency")),
        (client.get("guidance_ratio_pref"), clinician.get("guidance_ratio")),
    ]
    total = 0
    for c, k in dimensions:
        diff = abs(_to_int(c, 5) - _to_int(k, 5))
        total += max(0, 10 - diff)
    return (total / 60.0) * 70.0


def _clinical_fit(client: Dict[str, Any], clinician: Dict[str, Any]) -> Tuple[float, List[str]]:
    reasons: List[str] = []
    concerns = _norm_list(client.get("concerns"))[:3]
    focus = set(_norm_list(clinician.get("focus_areas_top")))
    tags = set(_norm_list(clinician.get("experience_tags")))

    concern_points = 0
    concern_hits = []
    for c in concerns:
        if c in focus:
            concern_points += 20
            concern_hits.append(f"primary focus in {c}")
        elif c in tags:
            concern_points += 10
            concern_hits.append(f"experience tag in {c}")
    concern_points = min(60, concern_points)
    if concern_hits:
        reasons.append("; ".join(concern_hits[:2]))

    client_acuity = acuity_from_intensity(_to_int(client.get("intensity"), 5))
    clinician_acuity = (clinician.get("acuity_comfort") or "moderate").lower()
    dist = _distance_acuity(client_acuity, clinician_acuity)
    if dist == 0:
        acuity_points = 25
    elif dist == 1:
        acuity_points = 10
    else:
        acuity_points = 0
    reasons.append(f"acuity {client_acuity} matched to clinician comfort {clinician_acuity}")

    risk_points = 0
    if client.get("flag_ipv"):
        if clinician.get("risk_ipv"):
            risk_points += 5
    if client.get("flag_sud"):
        if clinician.get("risk_sud"):
            risk_points += 5
    if client.get("flag_psychosis"):
        if clinician.get("risk_psychosis"):
            risk_points += 5

    score = float(min(100, concern_points + acuity_points + min(15, risk_points)))
    return score, reasons


def _alliance_fit(client: Dict[str, Any], clinician: Dict[str, Any]) -> Tuple[float, List[str]]:
    style = _component_style(client, clinician)
    orientation = _orientation_score(client.get("orientation_feel_preference"), clinician.get("orientation_feel"))
    spiritual = _spirituality_score(client.get("spirituality_preference"), clinician.get("spirituality_integration_stance"))
    score = min(100.0, style + orientation + spiritual)

    reasons = []
    for label, ck, kk in [
        ("structure", "structure_pref", "structure"),
        ("directness", "directness_pref", "directness"),
        ("pace", "pace_pref", "pace"),
        ("guidance", "guidance_ratio_pref", "guidance_ratio"),
    ]:
        diff = abs(_to_int(client.get(ck), 5) - _to_int(clinician.get(kk), 5))
        if diff <= 2:
            reasons.append(label)
    return score, reasons[:3]


def _hidden_fit(client: Dict[str, Any], clinician: Dict[str, Any]) -> float:
    points = (
        _hidden_q27_score(client.get("hidden_q27"), clinician)
        + _hidden_q28_score(client.get("hidden_q28"), clinician)
        + _hidden_q29_score(client.get("hidden_q29"), clinician)
    )
    return (points / 30.0) * 100.0


def _requires_risk_competence(client: Dict[str, Any], clinician: Dict[str, Any]) -> bool:
    if client.get("flag_ipv") and not clinician.get("risk_ipv"):
        return False
    if client.get("flag_psychosis") and not clinician.get("risk_psychosis"):
        return False
    if client.get("flag_sud") and not clinician.get("risk_sud"):
        return False
    return True


def _hard_filter(client: Dict[str, Any], clinician: Dict[str, Any]) -> Tuple[bool, int, List[str]]:
    reasons = []
    if not clinician.get("is_accepting_new_clients"):
        reasons.append("not accepting")

    client_state = (client.get("client_state") or "").strip()
    states = set(_norm_list(clinician.get("legal_states")))
    if client_state and client_state not in states:
        reasons.append("state mismatch")

    if not _format_compatible(client.get("format_preference"), _norm_list(clinician.get("formats"))):
        reasons.append("format mismatch")

    if not _modality_compatible(client.get("modality_requested"), _norm_list(clinician.get("modalities_offered"))):
        reasons.append("modality mismatch")

    language = (client.get("language") or "").strip().lower()
    clinician_lang = {x.lower() for x in _norm_list(clinician.get("languages"))}
    if language and language not in clinician_lang:
        reasons.append("language mismatch")

    if not _payment_compatible(client.get("payment_pref"), _norm_list(clinician.get("payment_options"))):
        reasons.append("payment mismatch")

    overlap = _availability_overlap_count(
        _norm_list(client.get("availability_blocks")),
        _norm_list(clinician.get("availability_blocks")),
    )
    if overlap == 0:
        reasons.append("availability mismatch")

    if not _requires_risk_competence(client, clinician):
        reasons.append("risk competence mismatch")

    return len(reasons) == 0, overlap, reasons


def _build_rationale(clinician: Dict[str, Any], client: Dict[str, Any], clinical_reasons: List[str], style_hits: List[str], hidden_score: float, overlap: int) -> List[str]:
    reasons = []
    if clinical_reasons:
        reasons.append(f"Clinical fit: {clinical_reasons[0]}")
    if len(clinical_reasons) > 1:
        reasons.append(f"Acuity/risk: {clinical_reasons[1]}")
    if style_hits:
        reasons.append(f"Style alignment on {', '.join(style_hits)}")

    q27 = (client.get("hidden_q27") or "E").upper()
    q28 = (client.get("hidden_q28") or "D").upper()
    q29 = (client.get("hidden_q29") or "D").upper()
    reasons.append(f"Hidden mismatch alignment Q27={q27}, Q28={q28}, Q29={q29} (score {hidden_score:.1f})")

    reasons.append(
        f"Logistics matched: {client.get('format_preference')} format, {client.get('language')} language, {overlap} availability overlap(s)"
    )
    return reasons


def match_client_to_clinicians(client: Dict[str, Any], clinicians: List[Dict[str, Any]], top_n: int = 3) -> Dict[str, Any]:
    if client.get("immediate_danger") or client.get("self_harm") == "yes-with plan":
        return {
            "status": "routed_to_triage",
            "message": "Immediate safety triage required based on screening flags.",
            "ranked": [],
        }

    filtered = []
    for clinician in clinicians:
        ok, overlap, _ = _hard_filter(client, clinician)
        if ok:
            filtered.append((clinician, overlap))

    if (client.get("flag_ipv") or client.get("flag_psychosis") or client.get("flag_sud")) and not filtered:
        return {
            "status": "routed_to_triage",
            "message": "No clinician met required risk competence for flagged safety concerns.",
            "ranked": [],
        }

    scored = []
    for clinician, overlap in filtered:
        clinical, clinical_reasons = _clinical_fit(client, clinician)
        alliance, style_hits = _alliance_fit(client, clinician)
        hidden = _hidden_fit(client, clinician)
        identity_fit, identity_weight = _identity_fit(client, clinician)

        if identity_weight > 0:
            total = (clinical * 0.40) + (alliance * 0.40) + (hidden * 0.15) + (identity_fit * 0.05)
        else:
            total = (clinical * 0.45) + (alliance * 0.45) + (hidden * 0.10)

        rationale = _build_rationale(clinician, client, clinical_reasons, style_hits, hidden, overlap)
        scored.append(
            {
                "clinician_id": clinician.get("clinician_id"),
                "name": clinician.get("name"),
                "role": clinician.get("role"),
                "total_score": round(total, 2),
                "clinical_fit": round(clinical, 2),
                "alliance_fit": round(alliance, 2),
                "hidden_mismatch_fit": round(hidden, 2),
                "identity_fit": round(identity_fit, 2),
                "availability_overlap": overlap,
                "caseload_current": _to_int(clinician.get("caseload_current"), 9999),
                "rationale_summary": rationale,
            }
        )

    scored.sort(
        key=lambda x: (
            -x["total_score"],
            -x["clinical_fit"],
            -x["availability_overlap"],
            x["caseload_current"],
        )
    )

    # Tie-break preference when scores are within 3 points.
    if len(scored) > 1:
        i = 0
        while i < len(scored) - 1:
            a, b = scored[i], scored[i + 1]
            if abs(a["total_score"] - b["total_score"]) <= 3:
                if b["clinical_fit"] > a["clinical_fit"]:
                    scored[i], scored[i + 1] = b, a
            i += 1

    top = scored[: max(1, top_n)]
    return {
        "status": "new" if top else "routed_to_triage",
        "message": "Ranked clinician recommendations generated." if top else "No eligible clinicians after hard filters.",
        "ranked": top,
    }


def minimal_client_metadata(client: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "client_state": client.get("client_state"),
        "client_city": client.get("client_city"),
        "format_preference": client.get("format_preference"),
        "modality_requested": client.get("modality_requested"),
        "language": client.get("language"),
        "payment_pref": client.get("payment_pref"),
        "concern_categories_selected": _norm_list(client.get("concerns"))[:3],
        "acuity_band": acuity_from_intensity(_to_int(client.get("intensity"), 5)),
        "safety_routing_flags": {
            "immediate_danger": bool(client.get("immediate_danger")),
            "self_harm_with_plan": client.get("self_harm") == "yes-with plan",
            "ipv_flag": bool(client.get("flag_ipv")),
            "psychosis_flag": bool(client.get("flag_psychosis")),
            "sud_flag": bool(client.get("flag_sud")),
        },
        "urgency_level": client.get("urgency"),
    }
