"""Retest finding: PUT /admin/config stored values of the wrong type.

`analysis.cloud_threshold = "abc"` was accepted (HTTP 200), after which
GET /admin/config failed with HTTP 500 for every administrator because the
row could no longer be converted to its declared int type.
"""
import pytest
from pydantic import ValidationError

from app.schemas.admin import AdminProfileUpdateRequest, AdminUserCreateRequest
from app.schemas.user import UserRegisterRequest
from app.services.config_service import validate_config_value_types


@pytest.mark.parametrize("key,value", [
    ("analysis.cloud_threshold", "abc"),
    ("analysis.cloud_threshold", ""),
    ("analysis.cloud_threshold", 12.5),
    ("analysis.cloud_threshold", True),
    ("analysis.max_pixels", "x1"),
    ("analysis.max_pixels", float("nan")),
    ("arcgis.enabled", "mungkin"),
    ("arcgis.enabled", 3),
    ("carbon.bluecarbon_profiles", "{bukan json"),
    ("carbon.bluecarbon_profiles", 5),
])
def test_values_that_do_not_match_the_declared_type_are_rejected_with_the_key_named(key, value):
    errors = validate_config_value_types({key: value})
    assert list(errors) == [key]
    assert key in errors[key]


@pytest.mark.parametrize("key,value", [
    ("analysis.cloud_threshold", 15),
    ("analysis.cloud_threshold", "15"),
    ("analysis.max_pixels", 1e13),
    ("analysis.max_pixels", "5000000"),
    ("arcgis.enabled", True),
    ("arcgis.enabled", "false"),
    ("carbon.bluecarbon_profiles", []),
    ("carbon.bluecarbon_profiles", "[]"),
    ("app.name", "SAVEGEO"),
    ("ai.openai_api_key", ""),
    ("not.in.catalog", "anything"),
])
def test_matching_or_untyped_values_pass(key, value):
    assert validate_config_value_types({key: value}) == {}


def test_only_the_offending_keys_are_reported():
    errors = validate_config_value_types({"analysis.cloud_threshold": "abc", "analysis.num_pixels": 5000, "app.name": "x"})
    assert list(errors) == ["analysis.cloud_threshold"]


@pytest.mark.parametrize("model,extra", [
    (AdminUserCreateRequest, {"full_name": "A", "password": "Password123!"}),
    (UserRegisterRequest, {"email": "a@example.test", "password": "Password123!"}),
])
@pytest.mark.parametrize("username", ["", "   ", "\t"])
def test_blank_usernames_are_rejected_when_creating_accounts(model, extra, username):
    with pytest.raises(ValidationError) as info:
        model(username=username, **extra)
    assert "Username wajib diisi" in str(info.value)


def test_blank_username_is_rejected_when_updating_an_admin_profile():
    with pytest.raises(ValidationError) as info:
        AdminProfileUpdateRequest(username=" ", full_name="A")
    assert "Username wajib diisi" in str(info.value)


def test_valid_usernames_are_kept_but_trimmed():
    assert AdminUserCreateRequest(username="  budi ", full_name="A", password="Password123!").username == "budi"
    assert UserRegisterRequest(username="siti", email="s@example.test", password="Password123!").username == "siti"
