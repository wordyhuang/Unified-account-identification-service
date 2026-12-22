from common.errors import ErrorCode, ERROR_MESSAGES


def test_saas_error_codes():
    expected = {
        ErrorCode.SIGNUP_DISABLED: -11001,
        ErrorCode.SIGNUP_CODE_INVALID: -11002,
        ErrorCode.SIGNUP_CODE_EXPIRED: -11003,
        ErrorCode.SIGNUP_SEND_FAILED: -11004,
        ErrorCode.SIGNUP_SLUG_UNAVAILABLE: -11005,
        ErrorCode.SIGNUP_TARGET_REGISTERED: -11006,
        ErrorCode.SIGNUP_USERNAME_OCCUPIED: -11007,
        ErrorCode.QUOTA_EXCEEDED: -11101,
    }
    for code, value in expected.items():
        assert code == value
        assert ERROR_MESSAGES.get(code)
