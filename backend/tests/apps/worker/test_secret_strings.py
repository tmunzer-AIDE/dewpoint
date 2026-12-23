# SPDX-License-Identifier: Apache-2.0
"""What of a secret URL joins the run's secret index (plugins-3 D5): the URL, and its path, path segments and query
values of 8 characters or more, each as written (percent-encoded) and decoded, since an output could repeat either
(the 3c-1 review, finding 5)."""

from dewpoint.apps.worker.network import secret_strings

TOKEN = "c" * 20


def test_a_query_values_raw_and_decoded_forms_are_secrets() -> None:
    url = f"https://chat.googleapis.com/v1/spaces/AAAAbCd12/messages?key=AIzaSyKKKK&token={TOKEN}%3D"
    found = secret_strings({"webhook_url": url})
    assert {url, f"{TOKEN}%3D", f"{TOKEN}=", "AIzaSyKKKK", "AAAAbCd12"} <= set(found)


def test_a_path_segments_raw_and_decoded_forms_are_secrets() -> None:
    url = f"https://hooks.example.com/in/{TOKEN}%2Fx%20y"
    found = set(secret_strings({"url": url}))
    assert {f"{TOKEN}%2Fx%20y", f"/in/{TOKEN}%2Fx%20y", TOKEN, f"/in/{TOKEN}/x y"} <= found


def test_short_parts_alone_arent_secrets() -> None:
    found = secret_strings({"url": "https://hooks.example.com/in/abc?k=xyz"})
    assert found == ["https://hooks.example.com/in/abc?k=xyz"]


def test_a_header_values_token_is_a_secret_without_its_scheme() -> None:
    """A connection's header value written with its scheme (`Bearer <token>`): an answer may repeat the token alone."""
    assert secret_strings({"auth_value": f"Bearer {TOKEN}"}) == [f"Bearer {TOKEN}", TOKEN]
    assert secret_strings({"auth_value": "Basic dXNlcjpwYXNzd29yZA=="})[:2] == [
        "Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA==",
    ]  # fmt: skip


def test_a_short_token_or_one_with_other_characters_is_a_secret_too() -> None:
    """Any token as long as the index's shortest secret, whatever it is written with."""
    assert secret_strings({"auth_value": "Bearer abc123"}) == ["Bearer abc123", "abc123"]
    assert secret_strings({"auth_value": "Token ab:cd,ef"}) == ["Token ab:cd,ef", "ab:cd,ef"]
    assert secret_strings({"auth_value": "Bearer abc"}) == ["Bearer abc"]  # shorter would mask ordinary text


def test_a_basic_values_user_and_password_are_secrets_decoded() -> None:
    """`Basic` carries base64 of `user:password`: an answer may repeat either part as it was typed."""
    found = secret_strings({"auth_value": "Basic dXNlcjpwYXNzd29yZA=="})
    assert set(found) == {"Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA==", "user:password", "password"}
    no_colon = secret_strings({"auth_value": "Basic bm90LWEtcGFpcg=="})
    assert set(no_colon) == {"Basic bm90LWEtcGFpcg==", "bm90LWEtcGFpcg==", "not-a-pair"}
    assert set(secret_strings({"auth_value": "Basic !!!!not-base64"})) == {"Basic !!!!not-base64", "!!!!not-base64"}
    short = secret_strings({"auth_value": "Basic dTpwdw=="})  # "pw" alone would mask ordinary text
    assert set(short) == {"Basic dTpwdw==", "dTpwdw==", "u:pw"}


def test_a_basic_values_user_is_the_secret_when_no_real_password_follows() -> None:
    """Some APIs take their key as the user, with an empty or one-character password."""
    assert set(secret_strings({"auth_value": "Basic c2tfa2V5XzEyMzQ1Og=="})) == {
        "Basic c2tfa2V5XzEyMzQ1Og==",
        "c2tfa2V5XzEyMzQ1Og==",
        "sk_key_12345:",
        "sk_key_12345",
    }
    assert "sk_key_12345" in secret_strings({"auth_value": "Basic c2tfa2V5XzEyMzQ1Ong="})
    assert "user" not in secret_strings({"auth_value": "Basic dXNlcjpwYXNzd29yZA=="})  # a short name beside a password
    filler = secret_strings(
        {"auth_value": "Basic Z2hwX2FiY2RlZjEyMzQ1Njp4LW9hdXRoLWJhc2lj"}
    )  # a key as the user, beside a filler password
    assert {"ghp_abcdef123456", "x-oauth-basic", "ghp_abcdef123456:x-oauth-basic"} <= set(filler)


def test_only_a_scheme_and_one_token_is_split() -> None:
    for whole in ("correct horse battery", "Bearer abc", "a b", TOKEN, f"two words {TOKEN}", f"Bearer {TOKEN} x"):
        assert secret_strings({"password": whole}, minimum=1) == [whole]
