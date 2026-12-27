from hub.identity import agent_id, new_key, public_hex, sign, signed_text, verify

ARGS = ("a1b2", "POST", "/jobs/1", 1000, "n1", b"body")


def test_signature_fails_if_any_part_changes():
    key = new_key()
    pub = public_hex(key)
    sig = sign(key, *ARGS)
    original = signed_text(*ARGS)
    changes = ["ffff", "GET", "/jobs/2", 1001, "n2", b"other"]
    changed = [signed_text(*ARGS[:i], new, *ARGS[i + 1:]) for i, new in enumerate(changes)]
    assert verify(pub, sig, original)
    assert not any(verify(pub, sig, t) for t in changed)
    assert not verify(public_hex(new_key()), sig, original)


def test_field_boundaries_cannot_shift():
    assert signed_text("a", "POST", "/x\ny", 1, "n", b"") != signed_text("a", "POST\n/x", "y", 1, "n", b"")


def test_malformed_signature_is_false():
    text = signed_text(*ARGS)
    pub = public_hex(new_key())
    for bad_pub, bad_sig in [(pub, "zz"), (pub, ""), (pub, None), ("zz", "00" * 64), (None, "00" * 64)]:
        assert verify(bad_pub, bad_sig, text) is False


def test_agent_id_is_16_hex_chars():
    pub = public_hex(new_key())
    assert len(agent_id(pub)) == 16 and int(agent_id(pub), 16) >= 0
    assert agent_id(pub) != agent_id(public_hex(new_key()))
