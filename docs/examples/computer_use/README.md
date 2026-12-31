# computer_use

Watch a `CugaAgent` operate an application through its screens.

The agent is asked to cancel an order. It signs on, finds the order, fills in the form, and stops before the action that cancels it. You are asked in the terminal, and it goes on when you agree.

The application is a small order desk that the example starts itself, in three forms: a web application in a browser, a program on a character terminal, and the same desk on text screens in memory. The agent, its tools and its rules are the same for all three. Only the environment, the profile and the procedures differ, and those are data.

The same example runs an application of your own that you describe in files: see [An application of your own](#an-application-of-your-own).

## Run it

```bash
cd docs/examples/computer_use
uv run --project ../../../ python main.py
```

A browser window opens. Put the terminal next to it, so that you see both. The example uses Playwright's Chromium, or the Chrome that is installed if there is none. To get Playwright's own: `uv run --project ../../../ playwright install chromium`.

| Command | What you see |
| --- | --- |
| `python main.py` | One model call starts the procedure `cancel-order`. Code takes its steps in the browser and stops before the one that changes data. You approve, and it finishes. 3 model calls |
| `python main.py --way steps` | No procedure: the model takes every step itself, one action per call. 9 model calls |
| `python main.py --way surprise` | A notice that nobody described covers the page in the middle of the procedure. The procedure stops, the model gets past the notice, and the procedure asks you again before it changes anything. 6 model calls, 2 approvals |
| `python main.py --way pictures` | The model is one that reads pictures: it is sent a picture of the page and answers with a position in it, and every position is turned into the element that is there. The same steps, the same approval, the same record. 9 model calls. Web only |
| `python main.py --screen terminal` | The order desk as a program of its own on a character terminal of its own. Only characters pass between it and the agent. What the terminal shows is drawn after every key. No browser is needed, and no Windows: it needs pseudo-terminals |
| `python main.py --screen text` | The same desk on text screens, in this process. No browser is needed |

Other options: `--headless` (no window), `--pause SECONDS` (the wait after each action), `--yes` (approve without being asked).

## What is real and what is not

Real: the `CugaAgent` and its loop, the tools and the instructions that `ComputerUse` gives it, the stop for approval, the browser or the terminal, and the application.

Not real, by default: the model. A stand-in follows a fixed plan, so the example needs no key and gives the same run every time. It is given what a model is given, and it reads the ids of the elements from the screen in its prompt.

With `--way pictures` the stand-in is one for a model that reads pictures. It answers as Fara does, with a click at a position, and it is told where each element is in the picture, since it cannot read one. Everything below it is what runs with a real model of that kind: the picture of the page, the element at a position, the tools, the stop for approval. With an application of your own, `picture_model: fara` in its `site.yaml` and a model of that family do the same.

## With a model

Configure CUGA as for any other example and add `--real-model`:

```bash
uv run --project ../../../ python main.py --real-model
```

Or name a model at a service that speaks the OpenAI protocol, and the two variables that hold its address and its key. With `--env-file`, those two variables are read from a file, and no other line of it:

```bash
uv run --project ../../../ python main.py --way steps \
  --model MODEL_NAME --base-url-env MY_SERVICE_URL --api-key-env MY_SERVICE_KEY --env-file ../../../.env
```

A model that reads pictures is named the same way, with `--way pictures`: the model then stands behind the translator, and no stand-in does. Fara1.5 can be served on your own machine. With Ollama, and the weights in the GGUF form that a third party published:

```bash
ollama pull hf.co/bartowski/Fara1.5-9B-GGUF:Q8_0        # 10 GB
printf 'FROM hf.co/bartowski/Fara1.5-9B-GGUF:Q8_0\nPARAMETER num_ctx 24000\nPARAMETER temperature 0\n' > Modelfile
ollama create fara15-9b -f Modelfile
export PICTURE_MODEL_URL=http://localhost:11434/v1 PICTURE_MODEL_KEY=none
uv run --project ../../../ python main.py --way pictures \
  --model fara15-9b --base-url-env PICTURE_MODEL_URL --api-key-env PICTURE_MODEL_KEY
```

Add `--picture-scale 1.5` and the model is sent each picture 1.5 times larger than the window. This model read an order number wrong at the size of the window and right in the larger picture, and each of its calls took a little more than twice as long. With an application of your own it is `picture_scale: 1.5` in its `site.yaml`.

The context has to hold the model's own instructions and three pictures: 6,500 tokens in the longest request that was seen, and 10,500 with pictures 1.5 times larger. A program that serves with a context of 4,096 cuts them. On a laptop with an M1 Max and 64 GB of memory this run took 112 seconds: 8 model calls, 6 actions, 1 approval, and the order was cancelled. [The design page](../../design/computer-use-agent/16-a-model-made-for-computer-use.md) says what the model did on thirteen tasks.

A task ends after 40 model calls that each take an action; `--most-calls N` changes that. The limit is kept as CUGA's limit of steps, in which a reply that takes no action counts half: a model that answers with nothing can make more calls before the task ends. With a model, the last line of a task also gives the tokens that the service reported.

Starting takes 7 to 9 seconds, and the example says so in its first lines. Only the first task pays for it. With a model, the example asks for another task when one is done, and `--task` can be given more than once:

```bash
uv run --project ../../../ python main.py --screen text --real-model \
  --task "What is the status of order 1183?" --task "Cancel order 1182 because the customer asked."
```

Every task is a conversation of its own, with a session of its own.

The example keeps its approval policy in a temporary database, not in your `cuga.db`.

## In CUGA's chat page

`server.py` starts a CUGA server that operates the order desk twice: on the web, in a browser window you can watch, and as a program on a terminal. It opens CUGA's chat page. You ask in the chat, and you approve in the chat. The terminal says what the two desks recorded.

```bash
uv run --project ../../../ python server.py --model MODEL_NAME \
  --base-url-env MY_SERVICE_URL --api-key-env MY_SERVICE_KEY --env-file ../../../.env
```

Or `--real-model` for the model that CUGA is configured with. The server needs a model that answers: the stand-in cannot be given to it. Starting takes about half a minute. Then ask, for example:

- What is the status of order 1183?
- Cancel order 1182 because the customer asked.
- On the order terminal, cancel order 1185 because it was ordered twice.

Before a change the chat shows a card with what will be done. The agent goes on when you press "Approve & Execute". The server's log and database are in a new temporary folder, and Ctrl-C stops all of it. `--port` (default 17860), `--headless` (no browser window), `--no-page` (the chat page is not opened).

## An application of your own

Describe it in a folder. Nothing in it is code:

```text
my-desk/
  site.yaml            which kind it is, where it starts, how it signs in, the rules
  profile.yaml         the screens that are known, and which actions change something (optional)
  procedures/
    cancel-order.yaml  one repeatable task per file (optional)
```

The smallest `site.yaml` for a web application:

```yaml
kind: web
start: https://desk.example/
sign_in:                 # leave out when there is no sign-in page
  user_field: User       # the fields and the button, as the page names them
  password_field: Password
  button: Sign on
  user: DESK_USER        # the names of two environment variables. No secret is written here
  password: DESK_PASSWORD  # pragma: allowlist secret
```

Check the files, then run a task. `--site` takes the folder, or its name under `.cuga/environments`:

```bash
uv run --project ../../../ python -m cuga.backend.computer_use.check my-desk
export DESK_USER=... DESK_PASSWORD=...  # pragma: allowlist secret
uv run --project ../../../ python main.py \
  --site my-desk --task "Cancel order 1182 because the customer asked." --real-model
```

With no `profile.yaml` nothing is known about the application, so every click and every key that may send something counts as a change: the agent stops and asks you before each one. Typing into a field is not asked about, since nothing is sent until a click or a key. Neither are the keys of a web page that send nothing: page down, page up and tab. A profile names the screens and says which actions change something, and then the agent asks only before those.

To get a first procedure, let the model take the steps once and draft one from that run. Name the values that change from run to run:

```bash
... python main.py --site my-desk --task "..." --real-model --way steps \
  --draft cancel-order --parameter order=1182 --parameter "reason=the customer asked"
```

The draft is written to `my-desk/procedures/cancel-order.yaml` with notes for the person who reviews it. Read it before it is used. The next run offers it to the model as one tool, and code takes its steps.

For a terminal application the kind is `terminal`, and `site.yaml` gives the `command` that starts the program. [The design document](../../design/computer-use-agent/08-terminal-and-files.md) has every setting.

### In an agent of your own, and in the CUGA server

Put the folder under `.cuga/environments` of the folder you start from, and name it:

```python
from cuga import CugaAgent

agent = CugaAgent(environments=["my-desk"])   # a name, a path, or a ComputerUse object
result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="t1")
```

The agent stops before an action that changes something, as it does for any tool that needs approval. In the CUGA server the same folder is named in the settings, and the chat page asks for the approval:

```toml
[computer_use]
environments = ["my-desk"]
```

The values that `site.yaml` names for the sign-in are read from the environment variables of the process. [What the server does and does not do](../../design/computer-use-agent/12-in-the-server.md).

To keep something of a screen from the model, the journal and the person who approves, name it in `profile.yaml`:

```yaml
masks:
  - element: {role: field, name: "Card number"}
  - text: '\b\d{4} \d{4} \d{4} \d{4}\b'
```

## Measure it

`evaluate.py` runs a set of tasks with a model, and code decides whether each run succeeded. For the order desk it looks into the desk after every run: what was cancelled, what was created.

```bash
uv run --project ../../../ python evaluate.py --screen text --real-model
# ok     status #1: 2 model calls, 6.5 s, 3,072 tokens read
# ...
# all    14/14 runs done right (100%), 12 of them as they should be (86%); 81 model calls, 181,427 tokens read
```

For an application of your own, write its tasks into `tasks.yaml` in its folder and give `--site FOLDER`:

```yaml
- name: number-of-a-company
  task: Find the company ACME LIMITED. What is its number?
  answer: ["00445790"]   # what the answer has to hold
  approvals: 0           # how often you have to be asked
```

`--runs N` runs every task N times, `--tasks NAME,NAME` runs some of them, and `--out FILE` keeps every run with its tool calls and their replies. [The design document](../../design/computer-use-agent/10-speed-and-evaluation.md) has the parts of a task and the results.

## Check it works (no key, nobody asked)

```bash
uv run --project ../../../ python check.py
# OK: text     procedure model calls  3, actions 10, approvals asked 1
# ...
```

Ten runs: the three desks, each in the three ways, and the web desk by pictures.

## Read on

- [The user guide](../../readme/computer-use.md): every setting, what the agent asks before, your own
  agent, the CUGA server, and what to set before real use.
- [The design and its results](../../design/computer-use-agent/README.md)
- [`demo.py`](demo.py): the whole example. `ComputerUse(environment=..., profile=..., procedures=...)`, `ComputerUse.from_folder(...)`, `create_agent()` and `open(thread_id)` are the parts to copy.
