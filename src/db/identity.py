"""Password/credential primitives. No default accounts or provisioning side effects."""
import hashlib
import hmac
import os

ITERATIONS = 600_000


def hash_password(password: str) -> str:
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError('密码长度须为12—1024字符')
    salt = os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f'pbkdf2_sha256${ITERATIONS}${salt}${digest}'


def verify_password(password: str, encoded: str) -> bool:
    try:
        name, iterations, salt, expected = encoded.split('$')
        count = int(iterations)
        if (name != 'pbkdf2_sha256' or not 600_000 <= count <= 2_000_000
                or len(salt) != 32 or len(expected) != 64):
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), count).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return False


def device_hash(secret: str) -> str:
    if not isinstance(secret, str) or not 32 <= len(secret) <= 256:
        raise ValueError('设备秘密格式无效')
    return hashlib.sha256(secret.encode()).hexdigest()
