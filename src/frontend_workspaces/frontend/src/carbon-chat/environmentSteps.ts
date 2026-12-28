/*
 *  Copyright IBM Corp. 2025
 *
 *  This source code is licensed under the Apache-2.0 license found in the
 *  LICENSE file in the root directory of this source tree.
 *
 *  @license
 */

// The steps of the agent that act on an application through its screen, shown as the work of one agent:
// a step with a line for each action, instead of a step of code for each call and another for its reply.
// The server names the application and the action of each such step; any other step is shown as before.

import { ReasoningStepOpenState, type ReasoningStep } from "@carbon/ai-chat";

/** One action, as the server tells it: before it is taken, with its arguments, or after, with its reply. */
interface ToldAction {
  action: string;
  args?: Record<string, unknown>;
  said?: string;
}

/** A step of the code agent that acts on one application. */
export interface EnvironmentStep {
  environment: string;
  actions: ToldAction[];
  /** The step tells what its actions did; otherwise it tells what they are about to do. */
  done: boolean;
}

/** The step that a code agent's event tells of when it acts on an application, or null for any other step. */
export function readEnvironmentStep(data: unknown): EnvironmentStep | null {
  let parsed: any = data;
  if (typeof data === "string") {
    try {
      parsed = JSON.parse(data);
    } catch {
      return null;
    }
  }
  if (!parsed || typeof parsed !== "object" || typeof parsed.environment !== "string") return null;
  if (!Array.isArray(parsed.actions)) return null;
  const actions = parsed.actions.filter((told: any) => told && typeof told.action === "string");
  return { environment: parsed.environment, actions, done: !parsed.code };
}

/** Text from the application, put into markdown as text: nothing in it is taken for markup. */
function plain(text: unknown): string {
  return String(text ?? "")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[\\`*_[\]~|#]/g, (mark) => `\\${mark}`)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function quoted(text: unknown): string {
  return `"${plain(text)}"`;
}

/** What was typed: a stored secret by its name, which is all the agent ever has of it. */
function typed(text: unknown): string {
  const value = String(text ?? "");
  return value.startsWith("secret:") ? `the stored secret ${plain(value.slice("secret:".length))}` : quoted(value);
}

/** The first sentence of a reply. A name in quotes may hold a full stop. */
function firstSentence(said: string): string {
  const sentence = said.match(/^(?:[^".]|"[^"]*")*\./)?.[0] ?? said;
  return sentence.length > 160 ? `${sentence.slice(0, 159).trimEnd()}…` : sentence;
}

function seconds(args: Record<string, unknown> | undefined): number {
  const wait = Number(args?.wait_seconds ?? 0);
  return Number.isFinite(wait) && wait > 0 ? wait : 0;
}

/** An action that is under way, in a few words. */
function doing({ action, args }: ToldAction): string {
  switch (action) {
    case "look":
      return seconds(args) ? `Waiting ${seconds(args)} s for the screen` : "Looking at the screen";
    case "click":
      return "Clicking";
    case "type":
      return `Typing ${typed(args?.text)}`;
    case "choose":
      return `Choosing ${quoted(args?.option)}`;
    case "press":
      return `Pressing ${plain(args?.key)}`;
    case "back":
      return "Going back";
    case "confirm":
      return "Asking for your approval";
    case "continue":
      return "Going on with the procedure";
    case "steps":
      return "Taking several steps";
    default:
      return action.startsWith("run_") ? `Running ${plain(action.slice(4).replace(/_/g, " "))}` : plain(action);
  }
}

/** What an action did, in a few words, from the reply the agent was given. A reply that says something
 * else than that the action was done is shown by its first sentence. */
function done({ action, said }: ToldAction, args: Record<string, unknown> | undefined): string {
  const reply = String(said ?? "").trim();
  if (action === "look" && /^(Already )?shown\b/i.test(reply)) {
    const again = /^Already/i.test(reply) ? "Looked at the screen again" : "Looked at the screen";
    return seconds(args) ? `Waited ${seconds(args)} s. ${again}` : again;
  }
  if (reply.startsWith("Done:")) {
    const aimed = reply.match(/^Done: \w+ on (\w+) ("(?:[^"]*)")\./);
    const target = aimed ? `${aimed[1]} ${quoted(aimed[2].slice(1, -1))}` : "";
    // Where the action led, when it led to another screen: one of the same state names its title, and a
    // screen that no state of the application's description fits is named by its title in the state line.
    const now = reply.match(/ The screen is now "([^"]*)"\./) ?? reply.match(/ State: not recognised, at "([^"]*)"\./);
    const led = now ? ` → ${plain(now[1])}` : "";
    switch (action) {
      case "click":
        return `${target ? `Clicked ${target}` : "Clicked"}${led}`;
      case "type":
        return `Typed ${typed(args?.text)}${target ? ` into ${target}` : ""}`;
      case "choose":
        return `Chose ${quoted(args?.option)}${target ? ` in ${target}` : ""}${led}`;
      case "press":
        return `Pressed ${plain(args?.key)}${led}`;
      case "back":
        return `Went back${led}`;
    }
  }
  if (reply.startsWith("Not done: this needs the user's approval")) return "Waited for your approval";
  return plain(firstSentence(reply)) || plain(action);
}

/** The work of the agent on one application while no other step comes between: a step with a line for each
 * action, and the action under way last. */
export class EnvironmentWork {
  readonly environment: string;
  private readonly lines: string[] = [];
  private underWay: ToldAction[] = [];

  constructor(environment: string) {
    this.environment = environment;
  }

  /** Takes in a step: the actions it is about to take, or what they did. */
  add(step: EnvironmentStep): void {
    if (!step.done) {
      this.underWay = step.actions;
      return;
    }
    step.actions.forEach((told, index) => this.lines.push(done(told, this.underWay[index]?.args ?? told.args)));
    this.underWay = [];
  }

  get step(): ReasoningStep {
    const count = this.lines.length;
    const working = this.underWay.map(doing).join(", ");
    const lines = [...this.lines, ...(working ? [`*${working}…*`] : [])];
    return {
      title: `Computer use agent · ${this.environment}${count ? ` · ${count} ${count === 1 ? "action" : "actions"}` : ""}`,
      content: lines.map((line, index) => `${index + 1}. ${line}`).join("\n"),
      open_state: ReasoningStepOpenState.DEFAULT,
    };
  }
}

/** Keeps the steps of one answer: a step that acts on an application joins the work on it that came just
 * before, and starts work of its own after any other step. Returns the steps as they are now. */
export function addEnvironmentStep(
  steps: ReasoningStep[],
  told: EnvironmentStep,
  kept: { work: EnvironmentWork | null; index: number },
): ReasoningStep[] {
  if (!kept.work || kept.work.environment !== told.environment || kept.index !== steps.length - 1) {
    kept.work = new EnvironmentWork(told.environment);
    kept.index = steps.length;
    steps.push(kept.work.step);
  }
  kept.work.add(told);
  steps[kept.index] = kept.work.step;
  return steps;
}
