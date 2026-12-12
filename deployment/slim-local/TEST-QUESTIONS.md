# Test questions for the default roster

This document gives questions to test the CUGA slim image with `default.yaml`.

## 1. Before you start

1. Start the container. Use the procedure in [README.md](README.md), step 3.
2. Make sure that the logs show `roster seed: 10 sub-agent(s)`.
3. Put this function in your shell:

```sh
ask() {
  python3 - "$1" <<'EOF'
import json, sys, urllib.request
req = urllib.request.Request("http://localhost:7860/run", json.dumps({"query": sys.argv[1]}).encode(),
    {"content-type": "application/json", "X-Gateway-Token": "local-test"})
d = json.load(urllib.request.urlopen(req, timeout=300))
print(d.get("answer") or d)
EOF
}
```

4. To send a question, type `ask "<question>"`.
5. To see which agent answers, open a second terminal and type:

```sh
docker logs -f cuga-slim 2>&1 | grep --line-buffered 'Delegating to'
```

> **NOTE:** If no `Delegating to` line shows, the supervisor gave the answer itself.

## 2. Agents in the roster

| Agent | Function | Tools |
|---|---|---|
| pricebot | Gives stock and crypto prices | cuga_finance |
| weatherbot | Gives the current weather for a city | cuga_web |
| geobot | Gives country data, locations, hikes and attractions | cuga_knowledge, cuga_geo |
| wiki_dive | Gives a full explanation of a topic from Wikipedia | cuga_knowledge |
| webpage_summarizer | Gives a summary of a web page | cuga_web |
| code_auditor | Examines code and gives metrics | cuga_code, cuga_web |
| pr_reviewer | Examines a pull request and finds risks | cuga_code, cuga_text |
| incident_triage | Gives the severity and first action for an alert | cuga_text |
| repo_watcher | Examines GitHub repository events | cuga_code, cuga_web, cuga_text |
| doc_screener | Examines Box files and comments | cuga_text, cuga_web |

## 3. Chat questions

### 3.1 pricebot

```
What is the current price of bitcoin?
What is the price of ETH, and what is its 24-hour change?
Give me the price of Solana, Cardano and Dogecoin.
Compare bitcoin and ethereum: price and 24h change for each.
What is the price of Apple stock?
How are NVDA and AMD stocks doing today?
Quote MSFT, GOOGL and AMZN.
Is Tesla up or down today?
What is the market cap of bitcoin?
```

### 3.2 weatherbot

```
What is the weather in Tokyo now?
Do I need an umbrella in London today?
What is the current temperature in Bangalore in Fahrenheit?
Compare the weather in New York and San Francisco now.
```

### 3.3 geobot

```
What is the capital and population of Portugal?
Which region is Mongolia in, and what is its capital?
What are the coordinates of the Eiffel Tower?
Find some hikes near Boulder, Colorado.
What attractions are there in Kyoto?
```

> **NOTE:** Hike questions can take up to 3 minutes. The supervisor can send them to more than one agent.

### 3.4 wiki_dive

```
Give me an in-depth explanation of how CRISPR works, with the sections you used.
Explain the history of the transistor in depth.
Explain the TCP/IP model section by section.
Tell me about the Apollo 11 mission, and give related articles.
```

### 3.5 webpage_summarizer

```
Summarize https://www.python.org/about/
Summarize https://en.wikipedia.org/wiki/Docker_(software)
List the main links on https://www.ibm.com
Search the web for "model context protocol" and summarize the best result.
```

> **NOTE:** Use a public URL. The agent cannot open pages that need a login.

### 3.6 code_auditor

```
Analyze this Python snippet and report its metrics: def fib(n): return n if n < 2 else fib(n-1) + fib(n-2)
What language is this? const add = (a, b) => a + b;
Check the syntax of: for i in range(10): print(i * i)
What language is this? fn main() { println!("hello"); }
```

> **CAUTION:** Do not send code that has a syntax error. The supervisor goes into a loop. After approximately 3 minutes, it stops at the 70-step limit.

## 4. Event questions

Event agents receive messages from GitHub, monitoring tools and Box. To do a test, type the message in the event format. Start the message with the tag, for example `[github/new_pr]`.

### 4.1 pr_reviewer

```
[github/new_pr] PR #42 'Remove auth check from /admin endpoint to fix flaky test' by dev123. Diff: -  if not user.is_admin: raise Forbidden()
[github/new_pr] PR #88 'Bump requests from 2.31 to 2.32' by dependabot. Changes requirements.txt only.
[github/new_pr] PR #101 'Store user passwords in plaintext for easier debugging' by intern7. Diff: - hash_password(pw) + pw
[github/review_requested] PR #57 'Rename public API field user_id to uid'.
```

### 4.2 incident_triage

```
[monitoring/alert] api-gateway p99 latency 4.2s (threshold 500ms) for 10 min in us-east; error rate 12%.
[monitoring/alert] disk usage 97% on db-primary-01, growing 2%/hour.
[github/new_issue] Login page returns 500 for all SSO users since 09:00 UTC deploy.
[github/new_issue] Typo in README install section: "pip instal".
[monitoring/alert] certificate for api.example.com expires in 3 days.
```

### 4.3 repo_watcher

```
[github/new_release] cuga-agent v0.4.3 released: adds slim image, fixes roster seeding.
[github/new_push] main: 3 commits by anu — bump uv.lock, fix Dockerfile.ubi.slim strip step, add slim README.
[github/new_branch] feature/nested-supervisors created by anu.
[github/new_collaborator] user ramesh-k added with write access.
[github/new_mention] @anu can you look at the flaky roster seed test?
```

### 4.4 doc_screener

Put the file text between the `--- contents of <file> ---` and `--- end ---` markers.

```
[box/new_file] --- contents of q3_notes.txt --- Q3 revenue up 14%. Churn down to 3%. Hiring freeze lifted in Nov. Launching EU region in Q1. --- end ---
[box/new_file] Job description: Senior Python engineer, 5+ yrs, FastAPI, Kubernetes. --- contents of resume_jdoe.txt --- Jane Doe. 7 years Python, built FastAPI services at Acme, ran EKS clusters. --- end ---
[box/new_file] Job description: Senior Python engineer, 5+ yrs, FastAPI, Kubernetes. --- contents of resume_bsmith.txt --- Bob Smith. 1 year Java internship, some HTML/CSS. --- end ---
[box/new_box_comment] On roadmap.docx: "Can we move the EU launch to Q2? Legal needs more time."
```

> **NOTE:** For a resume, the answer starts with MATCH or SKIP.

## 5. Routing tests

These questions show how the supervisor selects agents.

```
What is the price of bitcoin, and what is the weather in Miami?
Tell me about Japan, and find attractions in Tokyo.
Is Nvidia stock up today, and who started Nvidia?
Hi, what can you do?
```

> **NOTE:** For a question with two parts, the supervisor can use two agents. It can also answer only one part.

## 6. Known problems

| Problem | Example | Result |
|---|---|---|
| Code with a syntax error causes a loop | `def add(a, b) return a + b` | Stops at the 70-step limit after approximately 3 minutes |
| Some questions go to a different agent | `What is the capital of Kenya?` | Goes to wiki_dive, not geobot. The answer is correct. |
| The supervisor does not always delegate | The Box file question in 4.4 | The supervisor answers in approximately 1 second. No agent is used. |
| The first question after start is slow | Any question | The agent is built at its first use |

## 7. Test status

These tests used watsonx `openai/gpt-oss-120b`. Times are from one run.

| Agent | Tested | Time |
|---|---|---|
| pricebot | Yes | 7–12 s |
| weatherbot | Yes | 20 s |
| geobot | Yes | Up to 160 s |
| wiki_dive | Yes | 45–95 s |
| webpage_summarizer | Yes | 20 s |
| code_auditor | Yes (valid code only) | 8 s |
| pr_reviewer | Yes | 11 s |
| incident_triage | Yes | 5 s |
| repo_watcher | Yes | 4 s |
| doc_screener | Yes (no delegation) | 1 s |

Only some questions in each section were tested. The other questions are not tested.
