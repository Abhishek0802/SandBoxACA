"""Planner -> Worker -> Reviewer agent that runs inside the sandbox.

Uses only the standard library. It sends no API key: the sandbox egress policy
adds the Authorization header to requests for api.openai.com, so the key never
enters the sandbox. Reads the task from argv[1] and prints a JSON result.
"""

import json
import sys
import urllib.error
import urllib.request

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
MAX_TOTAL_TOKENS = 8000  # budget for the whole run (all agent calls)
usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def chat(model: str, system: str, user: str, *, json_mode: bool = False) -> str:
    if usage["total_tokens"] >= MAX_TOTAL_TOKENS:
        raise SystemExit(f"Token budget of {MAX_TOTAL_TOKENS} exceeded.")
    body = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 500,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}

    request = urllib.request.Request(
        OPENAI_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"OpenAI returned HTTP {exc.code}.") from exc

    for key in usage:
        usage[key] += payload.get("usage", {}).get(key, 0)
    content = payload["choices"][0]["message"]["content"]
    if not content:
        raise SystemExit("OpenAI returned an empty response.")
    return content.strip()


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as file:
        request = json.load(file)
    task, model = request["task"], request["model"]

    plan = json.loads(
        chat(
            model,
            "Break the user's task into 1 to 4 short, concrete steps. Return a "
            "JSON object with a 'steps' array of strings.",
            task,
            json_mode=True,
        )
    ).get("steps")
    if not isinstance(plan, list) or not 1 <= len(plan) <= 4:
        raise SystemExit("The Planner returned an invalid plan.")
    plan = [str(step) for step in plan]

    results = []
    for step in plan:
        output = chat(
            model,
            "You are the Worker. Carry out this one step of the user's task and "
            "give the result concisely. Use the earlier results for context.",
            json.dumps({"task": task, "step": step, "earlier_results": results}),
        )
        results.append({"step": step, "output": output})

    review = chat(
        model,
        "You are the Reviewer. Check the Worker's results against the task. "
        "Say briefly what is good, what is missing or wrong, and give a final "
        "verdict.",
        json.dumps({"task": task, "results": results}),
    )

    print(
        json.dumps({"plan": plan, "results": results, "review": review, "usage": usage})
    )


if __name__ == "__main__":
    main()
