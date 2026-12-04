"""Per-user LinkRoom model profile in Windows Credential Manager."""
import ctypes
import json
import os
from ctypes import wintypes

TARGET = "LinkRoom/ChatCompletions"
FIELDS = ("CHAT_MODEL_URL", "CHAT_MODEL_NAME", "CHAT_MODEL_API_KEY")


class Credential(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD), ("kind", wintypes.DWORD),
        ("target", wintypes.LPWSTR), ("comment", wintypes.LPWSTR),
        ("last_written", wintypes.FILETIME), ("size", wintypes.DWORD),
        ("blob", ctypes.c_void_p), ("persist", wintypes.DWORD),
        ("attribute_count", wintypes.DWORD), ("attributes", ctypes.c_void_p),
        ("alias", wintypes.LPWSTR), ("user", wintypes.LPWSTR),
    ]


def load_model_profile():
    if os.name != "nt" or any(key in os.environ for key in FIELDS):
        return
    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    saved = ctypes.POINTER(Credential)()
    if not api.CredReadW(ctypes.c_wchar_p(TARGET), 1, 0, ctypes.byref(saved)):
        return
    try:
        cred = saved.contents
        profile = json.loads(ctypes.string_at(cred.blob, cred.size).decode("utf-8"))
        if isinstance(profile, dict) and all(isinstance(profile.get(k), str) and profile[k] for k in FIELDS):
            os.environ.update({k: profile[k] for k in FIELDS})
    except (UnicodeError, ValueError):
        print("MODEL ignored invalid local credential profile", flush=True)
    finally:
        api.CredFree(saved)


if __name__ == "__main__":
    import argparse
    import getpass
    from urllib.parse import urlsplit

    parser = argparse.ArgumentParser(description="Save this user's LinkRoom model connection")
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    if os.name != "nt" or urlsplit(args.url).scheme != "https":
        parser.error("Saving a local profile requires Windows and an HTTPS endpoint")
    secret = getpass.getpass("Model API key: ").strip()
    if not secret:
        parser.error("Empty key")
    data = json.dumps(dict(zip(FIELDS, (args.url, args.model, secret)))).encode("utf-8")
    buf = ctypes.create_string_buffer(data)
    credential = Credential(kind=1, target=TARGET, size=len(data),
                            blob=ctypes.cast(buf, ctypes.c_void_p), persist=2, user=args.model)
    if not ctypes.WinDLL("Advapi32", use_last_error=True).CredWriteW(ctypes.byref(credential), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    print("Model profile saved for the current Windows user.")
