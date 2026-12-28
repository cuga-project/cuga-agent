# Step-loop measurement

Measures what one step costs in CUGA's function-calling loop. A step is one model call followed
by one tool call.

By default the model is scripted and the tool only returns text, so no provider is contacted and
the time around the model and the tool is CUGA's own. The tool returns an "observation" of a size
you choose, which shows what happens as tool results get larger and the turn gets longer.

> This is a separate tool from the Langfuse experiment harness in `src/system_tests/profiling/`
> and from the `startup/` and `memory/` tools. It shares no code with them.

## Quick start

```bash
# 30 steps with observations of 200, 4,000 and 24,000 characters
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py

# 50 steps, three runs of each configuration, policies off and on
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 50 --policy both --repeat 3

# State saved in a durable SQLite database instead of memory
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 50 --saver sqlite

# Every step waits for an approval that is given at once
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --scenario approve --steps 10

# A real model behind an OpenAI-compatible gateway. The two variables are read from the dotenv
# file and are never printed.
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 10 --sizes 4000 \
    --model MODEL_NAME --base-url-env MY_BASE_URL --api-key-env MY_API_KEY --env-file .env
```

Each configuration runs in a fresh subprocess with an empty env file, a temporary working
directory and a temporary database. A run reads nothing from the checkout it is started in and
leaves nothing behind except a results file under `results/`.

## What the table shows

| Column | Meaning |
| --- | --- |
| CUGA per step | The time from the model's reply to the tool, plus the time from the tool's result to the next model call. Median, 95th percentile, and the mean of the first and the last five steps |
| model | The time inside the model call. About zero for the scripted model |
| prompt at last step | Characters sent to the model at the last step |
| saved at last step | Bytes of state that the checkpoint saver serialized during the last step (in-memory saver only) |
| saved over the turn | The same, added up over the turn |
| saver files | Size of the SQLite files after the turn (`--saver sqlite` only) |
| turn start, turn end | The time before the first model call and after the last one |

With `--repeat`, each figure is the median over the runs. The results file keeps every run and
every step.

With the SQLite saver the writes run in the background, so they do not show up per step. They show
up in "turn end", where the turn waits for them, and in the size of the files.

## Files

| File | Content |
| --- | --- |
| `steptrace.py` | The tracer: named, timed spans. No third-party imports |
| `measure_step_loop.py` | The measurement: the parent starts one worker per configuration and prints the table |
| `results/` | One JSON file per invocation, git-ignored |

The tools are covered by `tests/unit/test_step_loop_profiling.py`.
