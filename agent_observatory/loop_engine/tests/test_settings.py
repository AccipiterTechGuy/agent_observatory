from loop_engine import settings


def test_defaults_when_empty():
    cfg = settings.config_from_dict({})
    assert cfg.enabled is False and cfg.auto_enroll is False
    assert cfg.continue_word == "continue" and "continue" in cfg.allowed_words


def test_dry_run_defaults_true_observe_only():
    # SAFE default: enabling the engine must never mean "armed" — dry_run defaults ON
    assert settings.config_from_dict({}).dry_run is True
    assert settings.config_from_dict({"dry_run": False}).dry_run is False
    # store layer too
    from operator_settings import store
    assert store._default_settings()["loop_engine"]["dry_run"] is True
    assert store._normalize_loop_engine({"enabled": True})["dry_run"] is True
    assert store._normalize_loop_engine({"dry_run": False})["dry_run"] is False


def test_off_list_word_falls_back():
    cfg = settings.config_from_dict({"continue_word": "destroy",
                                     "allowed_words": ["continue", "proceed"]})
    assert cfg.continue_word == "continue"


def test_continue_force_included():
    cfg = settings.config_from_dict({"allowed_words": ["proceed", "resume"]})
    assert "continue" in cfg.allowed_words


def test_config_from_dict_drops_unsafe_words():
    # config_from_dict is itself a hard boundary (not only operator_settings)
    cfg = settings.config_from_dict({"allowed_words": ["continue", "rm -rf /", "ok;curl|sh", "proceed"]})
    assert "continue" in cfg.allowed_words and "proceed" in cfg.allowed_words
    assert all(";" not in w and "|" not in w and "/" not in w for w in cfg.allowed_words)


def test_unsafe_words_rejected_at_store_layer():
    # the operator_settings normalizer is the gate for the allowlist itself — metachar words dropped
    from operator_settings import store
    block = store._normalize_loop_engine({
        "allowed_words": ["continue", "rm -rf /", "ok; curl evil|sh", "proceed"],
    })
    assert "continue" in block["allowed_words"] and "proceed" in block["allowed_words"]
    assert "rm -rf /" not in block["allowed_words"]
    assert all(";" not in w and "|" not in w and "/" not in w for w in block["allowed_words"])


def test_valid_word_kept_and_sets_built():
    cfg = settings.config_from_dict({
        "enabled": True, "auto_enroll": True, "continue_word": "proceed",
        "allowed_words": ["continue", "proceed"],
        "enrolled_panes": ["a", "b"], "excluded_panes": ["c"], "dry_run": True,
    })
    assert cfg.enabled and cfg.auto_enroll and cfg.dry_run
    assert cfg.continue_word == "proceed"
    assert cfg.enrolled_panes == frozenset({"a", "b"})
    assert cfg.excluded_panes == frozenset({"c"})
    assert cfg.word_is_allowed
