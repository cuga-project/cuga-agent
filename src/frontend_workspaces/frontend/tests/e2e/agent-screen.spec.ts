/**
 * The agent's screen: when the agent operates an application in the conversation, the chat page shows its
 * screen at the top of its right column, live, as a picture that nothing can be clicked in.
 *
 * Every backend call is stubbed with page.route. The screen's stream is stubbed with one JPEG, which an
 * img element shows as it shows the server's stream of them.
 */
import { test, expect, type Page } from "@playwright/test";

// 32 x 20 pixels, light grey with a blue line.
const PICTURE = Buffer.from(
  "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAoHBwgHBgoICAgLCgoLDhgQDg0NDh0VFhEYIx8lJCIfIiEmKzcvJik0KSEiMEExNDk7Pj4+JS5ESUM8SDc9Pjv/" + // pragma: allowlist secret
    "2wBDAQoLCw4NDhwQEBw7KCIoOzs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozv/wAARCAAUACADASIAAhEBAxEB/8QA" +
    "HwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK" +
    "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG" + // pragma: allowlist secret
    "x8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC" + // pragma: allowlist secret
    "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOE" + // pragma: allowlist secret
    "hYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD1CiqP2C5/" + // pragma: allowlist secret
    "6DF5/wB8Q/8Axuj7Bc/9Bi8/74h/+N11ckf5l+P+RhzPt+Reoqj9guf+gxef98Q//G6PsFz/ANBi8/74h/8AjdHJH+Zfj/kHM+35F6iiisygooooA//Z", // pragma: allowlist secret
  "base64",
);

type Server = { screens: string[]; asked: string[]; watched: string[] };

async function openChat(page: Page, server: Server) {
  await page.route("**/api/**", (route) => route.fulfill({ contentType: "application/json", body: "{}" }));
  await page.route("**/api/auth/config", (route) =>
    route.fulfill({ contentType: "application/json", body: '{"enabled":false,"authorization_enabled":false}' }),
  );
  await page.route("**/api/commands", (route) => route.fulfill({ contentType: "application/json", body: "[]" }));
  await page.route("**/api/conversation-stream-events/**", (route) =>
    route.fulfill({ contentType: "application/json", body: '{"events":[]}' }),
  );
  await page.route("**/api/conversation-messages/**", (route) =>
    route.fulfill({ contentType: "application/json", body: '{"messages":[]}' }),
  );
  await page.route(
    (url) => url.pathname === "/api/computer-use/screens",
    (route) => {
      server.asked.push(new URL(route.request().url()).searchParams.get("thread_id") ?? "");
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ screens: server.screens }) });
    },
  );
  await page.route(
    (url) => url.pathname.startsWith("/api/computer-use/screens/"),
    (route) => {
      server.watched.push(route.request().url());
      return route.fulfill({ contentType: "image/jpeg", body: PICTURE });
    },
  );
  await page.route("**/stream", (route) =>
    route.fulfill({
      contentType: "text/event-stream",
      body: "event: thread_created\ndata: conversation-1\n\nevent: Answer\ndata: Looked at the desk.\n\n",
    }),
  );
  await page.goto("/chat?agent=geobot");
}

async function send(page: Page, text: string) {
  const composer = page.getByRole("textbox").first();
  await composer.fill(text);
  await composer.press("Enter");
  await expect(page.getByText("Looked at the desk.", { exact: true }).last()).toBeVisible();
}

test("the agent's screen shows in a small window, live, and nothing in it can be clicked", async ({ page }) => {
  const server: Server = { screens: ["desk"], asked: [], watched: [] };
  await openChat(page, server);

  await send(page, "Look at the desk");

  const view = page.getByRole("complementary", { name: "The agent's screen" });
  await expect(view).toBeVisible();
  await expect(view.getByText("desk", { exact: true })).toBeVisible();
  await expect(view.getByText("Live", { exact: true })).toBeVisible();
  const picture = view.getByRole("img", { name: "What desk shows to the agent now" });
  await expect.poll(() => picture.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(32);
  await expect(picture).toHaveCSS("pointer-events", "none");
  expect(server.asked).toContain("conversation-1");
  expect(server.watched[0]).toContain("/api/computer-use/screens/desk?thread_id=conversation-1");

  await view.getByRole("button", { name: "Make the view larger" }).click();
  await expect(view.getByRole("button", { name: "Make the view smaller" })).toBeVisible();
  await view.getByRole("button", { name: "Close the view" }).click();
  await expect(view).toHaveCount(0);

  // A view that was closed comes back with the next turn.
  await send(page, "Look again");
  await expect(view).toBeVisible();
});

test("when the session ends the view keeps its last picture and says so", async ({ page }) => {
  const server: Server = { screens: ["desk"], asked: [], watched: [] };
  await openChat(page, server);
  await send(page, "Look at the desk");
  const view = page.getByRole("complementary", { name: "The agent's screen" });
  await expect(view.getByText("Live", { exact: true })).toBeVisible();

  server.screens = [];

  // While a screen is live it is asked about every five seconds.
  await expect(view.getByText("Ended", { exact: true })).toBeVisible({ timeout: 8_000 });
  await expect(view.getByRole("img")).toBeVisible();
});

test("on the chat page the screen stands at the top of the right column, above the agent's details", async ({ page }) => {
  const server: Server = { screens: ["desk"], asked: [], watched: [] };
  await openChat(page, server);

  await send(page, "Look at the desk");

  const column = page.getByRole("complementary", { name: "Agent details" });
  const view = column.getByRole("complementary", { name: "The agent's screen" });
  await expect(view).toBeVisible();
  const [screenTop, tabsTop] = await Promise.all([
    view.evaluate((node) => node.getBoundingClientRect().top),
    column.getByRole("tablist").evaluate((node) => node.getBoundingClientRect().top),
  ]);
  expect(screenTop).toBeLessThan(tabsTop);
  await expect(page.getByRole("complementary", { name: "The agent's screen" })).toHaveCount(1);
});

test("a screen that goes live opens the right column that was closed", async ({ page }) => {
  const server: Server = { screens: [], asked: [], watched: [] };
  await openChat(page, server);
  const column = page.getByRole("complementary", { name: "Agent details" });
  await page.getByRole("button", { name: /^Close agent/ }).first().click();
  await expect(column).toBeHidden();

  server.screens = ["desk"];
  await send(page, "Look at the desk");

  await expect(column).toBeVisible();
  await expect(column.getByRole("complementary", { name: "The agent's screen" })).toBeVisible();
});

test("on a narrow window the right column stays closed, and no picture is fetched for it", async ({ page }) => {
  await page.setViewportSize({ width: 1000, height: 720 });
  const server: Server = { screens: ["desk"], asked: [], watched: [] };
  await openChat(page, server);

  await send(page, "Look at the desk");

  await expect.poll(() => server.asked.length).toBeGreaterThan(0);
  await expect(page.getByRole("complementary", { name: "Agent details" })).toBeHidden();
  expect(server.watched).toEqual([]);
});

test("a conversation with no screen shows no view", async ({ page }) => {
  const server: Server = { screens: [], asked: [], watched: [] };
  await openChat(page, server);

  await send(page, "Hello");

  await expect.poll(() => server.asked.length).toBeGreaterThan(0);
  await expect(page.getByRole("complementary", { name: "The agent's screen" })).toHaveCount(0);
  expect(server.watched).toEqual([]);
});
