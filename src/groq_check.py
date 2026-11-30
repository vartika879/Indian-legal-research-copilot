import argparse
import os
import sys
import time

KEY_NAMES = ("GROQ_API_KEY",)
LIMIT_HEADERS = [
    ("x-ratelimit-limit-requests", "requests/day ki limit"),
    ("x-ratelimit-remaining-requests", "requests/day bachi"),
    ("x-ratelimit-limit-tokens", "tokens/minute ki limit"),
    ("x-ratelimit-remaining-tokens", "tokens/minute bachi"),
]


def load_key(env_path=".env"):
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
    print("  " + msg[:500].replace("\n", " "))
    if "429" in msg or "rate limit" in low or "rate_limit" in low:
        if "per day" in low or "(tpd)" in low or "(rpd)" in low:
            print("\nMatlab: aaj ki (daily) limit lag gayi. Kal dobara, ya chhota model try karo.")
        else:
            print("\nMatlab: per-minute limit lagi. 30 se 60 second ruko aur dobara chalao.")
    elif "404" in msg or "model_not_found" in low or "decommissioned" in low or "does not exist" in low:
        print(f"\nMatlab: model '{model}' nahi mila ya hata diya gaya. --list chalao aur list ka naam lo.")
    elif "401" in msg or "invalid_api_key" in low or "api key" in low:
        print("\nMatlab: key galat hai. console.groq.com/keys me check karo.")
    else:
        print("\nYe error samajh nahi aaya. Upar ki line mujhe bhej do (key mat bhejna).")


def list_models(client):
    resp = client.models.list()
    data = getattr(resp, "data", resp)
    ids = sorted({getattr(m, "id", "") for m in data if getattr(m, "active", True)})
    ids = [i for i in ids if i and "whisper" not in i.lower() and "tts" not in i.lower()]
    print(f"{len(ids)} models (audio wale hata diye):")
    for i in ids:
        print("  ", i)
    print("\nJawab likhne ke liye koi bada instruct/chat model lo (chhota 8B jaisa model citations me zyada galti karta hai).")
    print("Phir console.groq.com/settings/limits pe us model ki RPD aur TPD dekho.")
    return ids


def ask(client, model, prompt):
    t0 = time.time()
    msgs = [{"role": "user", "content": prompt}]
    headers = {}
    try:
        try:
            raw = client.chat.completions.with_raw_response.create(model=model, messages=msgs)
            resp, headers = raw.parse(), raw.headers
        except AttributeError:
            resp = client.chat.completions.create(model=model, messages=msgs)
    except Exception as ex:     # noqa: BLE001
        explain_error(ex, model)
        return False
    print("\nJawab:", (resp.choices[0].message.content or "").strip())
    u = getattr(resp, "usage", None)
    if u is not None:
        print(f"Tokens: input={getattr(u, 'prompt_tokens', '?')} output={getattr(u, 'completion_tokens', '?')} "
              f"total={getattr(u, 'total_tokens', '?')}")
    print(f"Time: {time.time() - t0:.1f} sec | model: {getattr(resp, 'model', model)}")
    shown = [(label, headers.get(h)) for h, label in LIMIT_HEADERS if headers and headers.get(h)]
    if shown:
        print("\nTumhari limits (is model ke liye, response headers se):")
        for label, v in shown:
            print(f"  {label}: {v}")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--model", default=os.environ.get("GROQ_MODEL", ""))
    ap.add_argument("--prompt", default="Reply with exactly this sentence: key theek kaam kar rahi hai")
    args = ap.parse_args()

    key, source = load_key()
    if not key:
        print("GROQ_API_KEY nahi mili. Project folder ki .env file me ek line likho:  GROQ_API_KEY=...")
        sys.exit(1)
    print(f"Key mili: {source}, lambai {len(key)} (key print nahi hogi)")

    try:
        from groq import Groq
    except ImportError:
        print("\ngroq package install nahi hai. Ye chalao:\n  .venv\\Scripts\\python.exe -m pip install -U groq")
        sys.exit(1)

    client = Groq(api_key=key)
    if args.list:
        list_models(client)
        return
    if not args.model:
        print("Pehle --list se model ka naam lo, phir:  python src/groq_check.py --model NAAM  (NAAM ki jagah asli naam likhna)")
        sys.exit(1)
    sys.exit(0 if ask(client, args.model, args.prompt) else 2)


if __name__ == "__main__":
    main()