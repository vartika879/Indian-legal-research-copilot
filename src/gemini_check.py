import argparse
import os
import sys
import time

KEY_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
DEFAULT_MODEL = "gemini-3.5-flash"   # docs ke main quickstart me yahi dikha tha; naam badal sakta hai, --list dekho


def load_key(env_path=".env"):
    """Environment se key lo; na mile to .env file se. Return (key, source) ya (None, None)."""
    for name in KEY_NAMES:
        val = os.environ.get(name, "").strip()
        if val:
            return val, f"environment variable {name}"
    if os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if k.strip() in KEY_NAMES and v:
                return v, f".env file ({k.strip()})"
    return None, None


def explain_error(ex, model):
    msg = str(ex)
    low = msg.lower()
    print(f"\nError: {type(ex).__name__}")
    print("  " + msg[:400].replace("\n", " "))
    if "404" in msg or "not_found" in low or "not found" in low:
        print(f"\nMatlab: model '{model}' nahi mila (naam galat ya ab nahi hai).")
        print("Ye chalao aur list me se koi Flash ya Flash-Lite naam lo:  python src/gemini_check.py --list")
    elif "429" in msg or "resource_exhausted" in low or "quota" in low:
        print("\nMatlab: free tier ki limit (per minute ya per day) lag gayi. Thoda ruko ya chhota model (Flash-Lite) try karo.")
        print("Limits AI Studio me dikhti hain. Daily limit Pacific time ke midnight pe reset hoti hai.")
    elif "401" in msg or "403" in msg or "api key" in low or "api_key" in low or "permission" in low:
        print("\nMatlab: key galat hai, ya is key ko is model ki permission nahi. AI Studio me key dobara check karo.")
    else:
        print("\nYe error samajh nahi aaya. Upar ki line mujhe bhej do (key mat bhejna).")


def list_models(client, limit=80):
    names = []
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None)
        if actions is not None and "generateContent" not in list(actions):
            continue
        names.append((getattr(m, "name", "") or "").replace("models/", ""))
    names = sorted(n for n in names if n)
    print(f"{len(names)} models (generateContent chalane wale):")
    for n in names[:limit]:
        print("  ", n)
    if len(names) > limit:
        print(f"   ... aur {len(names) - limit}")
    print("\nAgle step ke liye koi 'flash' ya 'flash-lite' naam chuno (preview wale se bacho, unki limits sakht hoti hain).")
    return names


def ask(client, model, prompt):
    t0 = time.time()
    try:
        resp = client.models.generate_content(model=model, contents=prompt)
    except Exception as ex:      # noqa: BLE001  (hum har error ko samjhake dikhana chahte hain)
        explain_error(ex, model)
        return False
    print("\nJawab:", (resp.text or "").strip())
    u = getattr(resp, "usage_metadata", None)
    if u is not None:
        print(f"Tokens: input={getattr(u, 'prompt_token_count', '?')} "
              f"output={getattr(u, 'candidates_token_count', '?')} "
              f"total={getattr(u, 'total_token_count', '?')}")
    print(f"Time: {time.time() - t0:.1f} sec | model: {model}")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="available models dikhao")
    ap.add_argument("--model", default=os.environ.get("GEMINI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--prompt", default="Reply with exactly this sentence: key theek kaam kar rahi hai")
    args = ap.parse_args()

    key, source = load_key()
    if not key:
        print("GEMINI_API_KEY nahi mili. PowerShell me:  $env:GEMINI_API_KEY = \"...\"  ya project folder me .env file me")
        print("GEMINI_API_KEY=... likho. (VS Code terminal restart karna padta hai agar variable system me set kiya ho.)")
        sys.exit(1)
    print(f"Key mili: {source}, lambai {len(key)} (key print nahi hogi)")

    try:
        from google import genai
    except ImportError:
        print("\ngoogle-genai install nahi hai. Ye chalao:")
        print("  .venv\\Scripts\\python.exe -m pip install -U google-genai")
        sys.exit(1)

    client = genai.Client(api_key=key)
    if args.list:
        list_models(client)
        return
    ok = ask(client, args.model, args.prompt)
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()