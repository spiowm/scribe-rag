from src.handlers.admin import render, render_quota

STATS = {
    "days": 7,
    "users": 3,
    "users_active": 2,
    "questions": 10,
    "questions_window": 5,
    "questions_today": 1,
    "median_secs": 14.2,
    "likes": 1,
    "dislikes": 0,
    "rated": [],
}

QUOTA = {
    "groups": [
        {
            "name": "Gemini Models",
            "windows": [
                {"window": "weekly", "left": 0.673, "reset": "2026-12-27T01:03:39Z"},
                {"window": "5h", "left": 1, "reset": "2026-12-24T00:54:17Z"},
            ],
        }
    ]
}


def test_quota_shows_left_and_reset_in_kyiv_time():
    assert render_quota(QUOTA)[1] == (
        "Gemini Models: тиждень 67% (оновиться 27.12 03:03) · 5 год 100%"
    )


def test_quota_without_number_and_error():
    unknown = {
        "groups": [
            {"name": "X", "windows": [{"window": "5h", "left": None, "reset": None}]}
        ]
    }
    assert render_quota(unknown)[1] == "X: 5 год ?"
    assert render_quota({"error": "a < b"}) == ["🔋 Ліміт agy: ✗ a &lt; b"]


def test_summary_with_and_without_quota():
    assert "Ліміт agy, залишок" in render({**STATS, "agy_quota": QUOTA})
    # LLM_PROVIDER=gemini: бекенд віддає null
    assert "Ліміт agy" not in render({**STATS, "agy_quota": None})
