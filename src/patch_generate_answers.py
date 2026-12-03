
import sys

PATH = "src/generate_answers.py"
s = open(PATH, encoding="utf-8").read()

if "GROQ_MAX_COMPLETION_TOKENS" in s:
    print("Ye file pehle se patched hai. Kuch karne ki zaroorat nahi.")
    sys.exit(0)

EDITS = [
    # 1) constant
    (
        '''MINUTE_LIMIT_WAIT = 30
''',
        '''MINUTE_LIMIT_WAIT = 30
GROQ_MAX_COMPLETION_TOKENS = int(os.environ.get("GROQ_MAX_TOKENS", "6000"))   # soch + jawab dono isi me ginte hain
''',
    ),
    # 2) norag prompt: same length rule as the RAG prompt
    (
        '''If you do not know, say so plainly and set "insufficient" to true.

QUESTION: {question}
"""''',
        '''If you do not know, say so plainly and set "insufficient" to true. Be concise: at most about 200 words.

QUESTION: {question}
"""''',
    ),
    # 3) Groq call: token cap in both attempts
    (
        '''            resp = self.client.chat.completions.create(model=self.model, messages=msgs,
                                                       response_format={"type": "json_object"})''',
        '''            resp = self.client.chat.completions.create(model=self.model, messages=msgs,
                                                       max_completion_tokens=GROQ_MAX_COMPLETION_TOKENS,
                                                       response_format={"type": "json_object"})''',
    ),
    (
        '''            resp = self.client.chat.completions.create(model=self.model, messages=msgs)
        u = getattr(resp, "usage", None)
        return {
            "text": resp.choices[0].message.content or "",
            "model_version": getattr(resp, "model", None),''',
        '''            resp = self.client.chat.completions.create(model=self.model, messages=msgs,
                                                       max_completion_tokens=GROQ_MAX_COMPLETION_TOKENS)
        u = getattr(resp, "usage", None)
        return {
            "text": resp.choices[0].message.content or "",
            "finish_reason": getattr(resp.choices[0], "finish_reason", None),
            "model_version": getattr(resp, "model", None),''',
    ),
    # 4) save finish_reason and show it in the log when the answer did not end normally
    (
        '''                "tokens": res["tokens"], "seconds": res["seconds"],
            }''',
        '''                "finish_reason": res.get("finish_reason"),
                "tokens": res["tokens"], "seconds": res["seconds"],
            }''',
    ),
    (
        '''                f"{res['seconds']}s{'  PARSE ERROR' if err else ''}")''',
        '''                f"{res['seconds']}s{'  PARSE ERROR' if err else ''}"
                f"{'  finish=' + str(res.get('finish_reason')) if res.get('finish_reason') not in (None, 'stop') else ''}")''',
    ),
]

# pehle sab check karo, tabhi likho (all or nothing)
for i, (old, _) in enumerate(EDITS, 1):
    n = s.count(old)
    if n != 1:
        print(f"Badlav {i}: jagah nahi mili (matches = {n}). Kuch nahi likha. Mujhe ye message bhejo.")
        sys.exit(1)

for old, new in EDITS:
    s = s.replace(old, new)

open(PATH, "w", encoding="utf-8").write(s)
print("Patched OK: 6 badlav lag gaye.")
