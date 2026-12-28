/**
 * The agent's work on an application, as the chat shows it: one step, "Computer use agent", with a line for
 * each action and no code, while it comes and in a conversation opened again. The server names the
 * application and the action of each such step; any other step of the code agent is shown as before.
 *
 * Every backend call is stubbed with page.route.
 */
import { test, expect, type Page } from "@playwright/test";

const THREAD = "5a1c39c0-60a4-4f43-9d7e-1f0c4b2e7a11";

function codeAgent(data: unknown): string {
  return `event: CodeAgent\ndata: ${typeof data === "string" ? data : JSON.stringify(data)}\n\n`;
}

const call = (action: string, args: Record<string, unknown>) =>
  codeAgent({
    code: `desk_${action}(${JSON.stringify(args)})`,
    execution_output: "",
    steps_summary: [],
    summary: "Tool calls issued, preparing to execute",
    variables: {},
    environment: "desk",
    actions: [{ action, args }],
  });

const reply = (action: string, said: string) =>
  codeAgent({
    code: "",
    execution_output: `desk_${action}: ${said}`,
    steps_summary: [],
    summary: "Tool calls completed",
    variables: {},
    environment: "desk",
    actions: [{ action, said }],
  });

// The agent looks, follows a link and types. What the application's page says may look like markup: a
// person is shown it as it is.
const ON_THE_DESK = [
  codeAgent("Find order 1183"),
  call("look", {}),
  reply("look", 'Shown. State: menu. Read the screen under "The application now".'),
  call("click", { element: "e2" }),
  reply("click", 'Done: click on link "Find an order". The screen is now "Order desk: find". State: find.'),
  call("type", { element: "e3", text: "<b>1183</b> *now*" }),
  reply("type", 'Done: type on field "Order <i>number</i>". The screen did not change. State: find.'),
];

const ANSWER = "Order 1183 is open.";

async function openChat(page: Page, stream: string[], history: string[] = []) {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/api/auth/config") body = { enabled: false, authorization_enabled: false };
    else if (path === "/api/ui/config") body = { agent_registry: false };
    else if (path === "/api/commands") body = [];
    else if (path === "/api/conversations")
      body = history.length
        ? [{ id: THREAD, title: "Find order 1183", timestamp: Date.parse("2026-12-20T12:00:00Z"), preview: "", status: "active" }]
        : [];
    else if (path.startsWith("/api/conversation-stream-events/"))
      body = {
        events: history.map((event, sequence) => {
          const name = event.slice("event: ".length, event.indexOf("\n"));
          return { event_name: name, event_data: event, sequence, timestamp: "2026-12-20T12:00:00" };
        }),
      };
    else if (path.startsWith("/api/conversation-messages/")) body = { messages: [] };
    else if (path === "/api/computer-use/screens") body = { screens: [] };
    return route.fulfill({ json: body });
  });
  await page.route("**/stream", (route) =>
    route.fulfill({
      contentType: "text/event-stream",
      body: [`event: thread_created\ndata: ${THREAD}\n\n`, ...stream, `event: Answer\ndata: ${ANSWER}\n\n`].join(""),
    }),
  );
  await page.goto("/chat");
}

async function send(page: Page, text: string) {
  const composer = page.getByRole("textbox").first();
  await composer.fill(text);
  await composer.press("Enter");
  await expect(page.getByText(ANSWER, { exact: true }).last()).toBeVisible();
}

/** The steps of the latest answer, opened. */
async function steps(page: Page) {
  const show = page.getByRole("button", { name: /Show details/i }).last();
  if (await show.isVisible()) await show.click();
  return page;
}

test("the agent's work on an application shows as one step with a line for each action, and no code", async ({ page }) => {
  await openChat(page, ON_THE_DESK);

  await send(page, "Find order 1183");
  await steps(page);

  const work = page.getByText("Computer use agent · desk · 3 actions", { exact: true });
  await expect(work).toBeVisible();
  await expect(page.getByText("Code Agent", { exact: true })).toHaveCount(1); // the step that is not on the desk
  await work.click();
  await expect(page.getByText("Looked at the screen", { exact: true })).toBeVisible();
  await expect(page.getByText('Clicked link "Find an order" → Order desk: find', { exact: true })).toBeVisible();
  const typed = page.getByText('Typed "<b>1183</b> *now*" into field "Order <i>number</i>"', { exact: true });
  await expect(typed).toBeVisible();
  await expect(typed.locator("b, i, em, strong")).toHaveCount(0);
  await expect(page.getByText("desk_click", { exact: false })).toHaveCount(0);
});

test("an action that is under way is the last line, until what it did comes", async ({ page }) => {
  await openChat(page, [
    ...ON_THE_DESK,
    call("click", { element: "e9" }),
    // A screen that the application's description does not know is named by its title in the state line.
    reply("click", 'Done: click on link "Our publisher". State: not recognised, at "Not allowed". Messages: None.'),
    call("confirm", { request: "r1", summary: "Cancel order 1183" }),
  ]);

  await send(page, "Cancel order 1183");
  await steps(page);

  await page.getByText("Computer use agent · desk · 4 actions", { exact: true }).click();
  await expect(page.getByText('Clicked link "Our publisher" → Not allowed', { exact: true })).toBeVisible();
  await expect(page.getByText("Asking for your approval…", { exact: true })).toBeVisible();
});

test("a conversation opened again shows the work on the application as it was shown", async ({ page }) => {
  await openChat(page, [], [
    'event: UserMessage\ndata: {"text": "Find order 1183"}\n\n',
    ...ON_THE_DESK,
    `event: Answer\ndata: ${ANSWER}\n\n`,
  ]);

  await page.getByText("Find order 1183", { exact: true }).first().click();
  await expect(page.getByText(ANSWER, { exact: true }).last()).toBeVisible();
  await steps(page);

  const work = page.getByText("Computer use agent · desk · 3 actions", { exact: true });
  await expect(work).toBeVisible();
  await work.click();
  await expect(page.getByText('Clicked link "Find an order" → Order desk: find', { exact: true })).toBeVisible();
  // A conversation opened again names that other step "CodeAgent", as it did before.
  await expect(page.getByText(/^Code ?Agent$/)).toHaveCount(1);
});
