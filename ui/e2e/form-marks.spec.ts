import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, logIn } from "./fake-api";

// A refused form marks each wrong field at the field, in words, and puts the focus on the first
// (#558). The server's refusals are routed in the browser, worded as the server words them (the
// rules and their sentences are tested in Python).

const URL = "http://192.0.2.10:8989";
const URL_WORDS =
  "The URL must start with http:// or https:// and name a host, with an optional port and base path. It cannot hold a user name, a query or a backslash.";
const SAVED = {
  kind: "fakearr",
  name: "main",
  url: URL,
  enabled: true,
  credential: { api_key: { source: "stored", set: true } },
  options: { timeout: 30 },
  confirmed: true,
};

const prob = (field: string, key: string | null, message: string) => ({ field, key, message });
const urlProblem = { field: "url", key: null, message: URL_WORDS };
const timeoutProblem = {
  field: "options",
  key: "timeout",
  message: "Timeout: must be at most 600",
};
const keyProblem = {
  field: "credential",
  key: "api_key",
  message: "Add the missing credential: api key.",
};

function refusal(
  ...problems: { field: string; key: string | null; message: string }[]
) {
  const first = problems[0];
  return {
    status: 400,
    body: {
      error: first?.message,
      field: first?.field,
      suggestion: null,
      problems,
    },
  };
}

async function open(
  page: Page,
  fake: FakeInstances,
  advanced = false,
  saved: Record<string, unknown> = SAVED,
): Promise<Locator> {
  fake.instances = [saved];
  await fake.install(page);
  await logIn(page);
  await page.evaluate(
    (on) =>
      window.localStorage.setItem("mcparr.instances.advanced", String(on)),
    advanced,
  );
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /main/ }).click();
  return page.getByRole("dialog", { name: "Edit main" });
}

async function describedBy(field: Locator): Promise<string> {
  const ids = (await field.getAttribute("aria-describedby")) ?? "";
  const texts: string[] = [];
  for (const id of ids.split(" ").filter((item) => item !== "")) {
    texts.push(
      (await field.page().locator(`[id="${id}"]`).textContent()) ?? "",
    );
  }
  return texts.join(" ");
}

test("a wrong address is marked at the URL field, with the focus there and its sentence tied to it", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem);
  await dialog.getByLabel("URL").fill("ftp://192.0.2.10:8989");
  await dialog.getByRole("button", { name: "Save" }).click();

  const field = dialog.getByLabel("URL");
  await expect(field).toHaveAttribute("aria-invalid", "true");
  await expect(field).toBeFocused();
  expect(await describedBy(field)).toBe(URL_WORDS);
  // The one wrong field: its sentence is the alert, and nothing else is.
  await expect(dialog.getByRole("alert")).toHaveCount(1);
  await expect(dialog.getByRole("alert")).toHaveText(URL_WORDS);
  // The address is refused, so no box says where the credential would go.
  await expect(dialog.getByRole("note")).toHaveCount(0);
});

test("a mark goes away when its field is changed, and the others stay", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem, timeoutProblem);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByLabel("URL")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute(
    "aria-invalid",
    "true",
  );

  await dialog.getByLabel("URL").fill(URL + "/");
  await expect(dialog.getByLabel("URL")).toHaveAttribute(
    "aria-invalid",
    "false",
  );
  await expect(dialog.getByText(URL_WORDS)).toHaveCount(0);
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  await expect(dialog.getByText("Timeout: must be at most 600")).toBeVisible();
});

test("two wrong fields are both marked, the focus is on the first in the page, and one alert counts them", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  // The server names the option first: the page's order puts the address first.
  fake.refuse = refusal(timeoutProblem, urlProblem);
  await dialog.getByRole("button", { name: "Save" }).click();

  await expect(dialog.getByLabel("URL")).toBeFocused();
  for (const [label, words] of [
    ["URL", URL_WORDS],
    ["Timeout (optional)", "Timeout: must be at most 600"],
  ] as const) {
    const field = dialog.getByLabel(label);
    await expect(field).toHaveAttribute("aria-invalid", "true");
    expect(await describedBy(field)).toContain(words);
  }
  // One alert, the count; the two sentences are read through their fields.
  await expect(dialog.getByRole("alert")).toHaveCount(1);
  await expect(dialog.getByRole("alert")).toHaveText("2 fields need a change.");
});

test("Test marks the wrong fields too, and the next Save starts clean", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByLabel("URL")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
});

test("a missing credential is marked at its field in Basic mode", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(keyProblem);
  await dialog.getByRole("button", { name: "Save" }).click();
  const field = dialog.getByLabel("API key", { exact: true });
  await expect(field).toHaveAttribute("aria-invalid", "true");
  await expect(field).toBeFocused();
  expect(await describedBy(field)).toBe("Add the missing credential: api key.");
  await field.fill("x");
  await expect(field).toHaveAttribute("aria-invalid", "false");
});

test("a wrong credential that comes from an environment variable is marked in Advanced mode", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.refuse = refusal({
    ...keyProblem,
    message: "An environment variable is not valid.",
  });
  const dialog = await open(page, fake, true);
  await dialog
    .getByRole("group", { name: "API key" })
    .getByLabel("Source")
    .selectOption("env");
  await dialog.getByRole("button", { name: "Save" }).click();
  const field = dialog.getByLabel("Variable name");
  await expect(field).toHaveAttribute("aria-invalid", "true");
  await expect(field).toBeFocused();
});

test("a field that Basic mode does not show says so and offers Show advanced, which focuses it", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake, false, {
    ...SAVED,
    credential: { api_key: { source: "env", env: "KEY_VAR" } },
  });
  fake.refuse = refusal({
    ...keyProblem,
    message: "An environment variable is not valid.",
  });
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(
    dialog.getByText("An environment variable is not valid."),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Show advanced" }).click();
  const field = dialog.getByLabel("Variable name");
  await expect(field).toBeFocused();
  await expect(field).toHaveAttribute("aria-invalid", "true");
});

test("an error that belongs to no field stands at the top of the form", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = {
    status: 400,
    body: { error: "This kind of app is not known." },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  const alert = dialog.getByRole("alert");
  await expect(alert).toHaveText("This kind of app is not known.");
  const top = await alert.boundingBox();
  const first = await dialog.getByLabel("Friendly name").boundingBox();
  expect(top?.y).toBeLessThan(first?.y ?? 0);
  await expect(dialog.getByLabel("URL")).toHaveAttribute(
    "aria-invalid",
    "false",
  );
});

test("an answer without the list of fields is still shown, above the form", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = {
    status: 400,
    body: { error: URL_WORDS, field: "url", suggestion: null },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(URL_WORDS);
});

test("a value the page cannot send is marked at its option, and nothing is sent", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  await dialog.getByLabel("Timeout (optional)").fill("many");
  await dialog.getByRole("button", { name: "Save" }).click();
  const field = dialog.getByLabel("Timeout (optional)");
  await expect(field).toHaveAttribute("aria-invalid", "true");
  await expect(field).toBeFocused();
  expect(await describedBy(field)).toBe("Timeout must be a whole number");
  expect(fake.writes()).toHaveLength(0);
});

test("a refused name is marked with its suggestion, as before", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = {
    status: 400,
    body: {
      error: "Names are lower case.",
      field: "name",
      suggestion: "radarr-4k",
      problems: [
        { field: "name", key: null, message: "Names are lower case." },
      ],
    },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByLabel("Id", { exact: true })).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  await expect(dialog.getByLabel("Id", { exact: true })).toBeFocused();
  await dialog.getByRole("button", { name: "Use radarr-4k" }).click();
  await expect(dialog.getByLabel("Id", { exact: true })).toHaveValue(
    "radarr-4k",
  );
});

// A refusal that comes back after the person changed the field must not mark it (#558).
async function held(fake: FakeInstances): Promise<() => void> {
  let release: () => void = () => undefined;
  fake.refuseGate = new Promise((resolve) => {
    release = resolve;
  });
  return release;
}

test("a refused Save that comes back after the address was changed does not mark it", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem, timeoutProblem);
  const release = await held(fake);
  await dialog.getByRole("button", { name: "Save" }).click();
  await dialog.getByLabel("URL").fill(URL + "/other");
  release();
  // The timeout was not changed: still marked. The address was: not marked, not focused.
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute("aria-invalid", "true");
  await expect(dialog.getByLabel("URL")).toHaveAttribute("aria-invalid", "false");
  await expect(dialog.getByText(URL_WORDS)).toHaveCount(0);
  await expect(dialog.getByLabel("Timeout (optional)")).toBeFocused();
});

test("when every refused field has changed since, one line says to save again", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem);
  const release = await held(fake);
  await dialog.getByRole("button", { name: "Save" }).click();
  await dialog.getByLabel("URL").fill(URL + "/other");
  release();
  await expect(dialog.getByRole("alert")).toHaveText("The form has changed since: save again.");
  await expect(dialog.getByLabel("URL")).toHaveAttribute("aria-invalid", "false");
  await expect(dialog.getByLabel("URL")).toHaveValue(URL + "/other");
});

test("the same holds for a refused Test", async ({ page }) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(timeoutProblem);
  const release = await held(fake);
  await dialog.getByRole("button", { name: "Test" }).click();
  await dialog.getByLabel("Timeout (optional)").fill("45");
  release();
  await expect(dialog.getByRole("alert")).toHaveText("The form has changed since: save again.");
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute("aria-invalid", "false");
});

test("a value the page cannot send is marked at its field with Advanced on too", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake, true);
  await dialog.getByLabel("Retries (optional)").fill("abc");
  await dialog.getByRole("button", { name: "Save" }).click();
  const field = dialog.getByLabel("Retries (optional)");
  await expect(field).toHaveAttribute("aria-invalid", "true");
  await expect(field).toBeFocused();
  expect(fake.writes()).toHaveLength(0);
});

test("a new instance's refused address is marked, and the form works by keyboard alone", async ({
  page,
}) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await dialog.getByLabel("Id", { exact: true }).fill("fresh");
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByLabel("API key", { exact: true }).fill("fake-api-key-0000");
  fake.refuse = refusal(urlProblem);
  // Enter in a field saves, as a person at a keyboard would.
  await dialog.getByLabel("API key", { exact: true }).press("Enter");
  const field = dialog.getByLabel("URL");
  await expect(field).toBeFocused();
  await expect(field).toHaveAttribute("aria-invalid", "true");
  // Typing in the focused field clears its mark with no pointer.
  await page.keyboard.press("End");
  await page.keyboard.type("/x");
  await expect(field).toHaveAttribute("aria-invalid", "false");
});

test("a refusal from a proxy in front, which is HTML and not JSON, is said at the top and marks nothing", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  await page.route(/\/api\/v1\/instances\/main$/, (route) =>
    route.request().method() === "GET"
      ? route.fallback()
      : route.fulfill({
          status: 502,
          contentType: "text/html",
          body: "<html><body>Bad gateway</body></html>",
        }),
  );
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveCount(1);
  await expect(dialog.getByLabel("URL")).toHaveAttribute("aria-invalid", "false");
  await expect(dialog.getByRole("button", { name: "Save" })).toBeEnabled();
});

// The browser checks nothing on this form (#613): its own bubble ("Please enter a URL.") stopped
// Save before the server could mark every wrong field. Each rule it enforced is the server's now:
// an empty id, an empty address and an empty key are refused and marked like any other.
test("an address that is not an address is sent and marked, not stopped by the browser", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(urlProblem);
  await dialog.getByLabel("URL").fill("not an address");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByLabel("URL")).toHaveAttribute("aria-invalid", "true");
  await expect(dialog.getByLabel("URL")).toBeFocused();
  expect(fake.calls.filter((call) => call.method !== "GET")).toHaveLength(1);
  // No bubble of the browser's: the field's validity is not consulted.
  expect(await dialog.getByLabel("URL").evaluate((el) => (el as HTMLInputElement).validationMessage)).not.toBe("");
  await expect(page.locator("#instance-form")).toHaveAttribute("novalidate", "");
});

test("empty required fields are of the id and the key are marked by the server's sentences, all at once", async ({
  page,
}) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  fake.refuse = refusal(
    prob("name", null, "An id has lower case letters, digits and dashes."),
    prob("url", null, "A URL is required for this app."),
    prob("credential", "api_key", "Enter a value for api key."),
  );
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByRole("button", { name: "Save" }).click();
  for (const label of ["Id", "URL", "API key"]) {
    await expect(dialog.getByLabel(label, { exact: true })).toHaveAttribute("aria-invalid", "true");
  }
  await expect(dialog.getByLabel("Id", { exact: true })).toBeFocused();
  await expect(dialog.getByRole("alert")).toHaveText("3 fields need a change.");
});

test("the page's own faults are shown together, the empty address among them, and nothing is sent", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  await dialog.getByLabel("URL").fill("");
  await dialog.getByLabel("Timeout (optional)").fill("many");
  await dialog.getByLabel("Ratio (optional)").fill("x");
  for (const button of ["Save", "Test"]) {
    await dialog.getByRole("button", { name: button }).click();
    for (const [label, words] of [
      ["URL", "A URL is required for this app."],
      ["Timeout (optional)", "Timeout must be a whole number"],
      ["Ratio (optional)", "Ratio must be a number"],
    ] as const) {
      const field = dialog.getByLabel(label);
      await expect(field).toHaveAttribute("aria-invalid", "true");
      expect(await describedBy(field)).toContain(words);
    }
    await expect(dialog.getByRole("alert")).toHaveText("3 fields need a change.");
    await expect(dialog.getByLabel("URL")).toBeFocused();
  }
  expect(fake.writes()).toHaveLength(0);
});

// Where the page refuses a field itself, the server is asked what else is wrong, so that one press
// marks every field (#619).
test("the page's faults and the server's are marked by one press, and nothing is saved", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  await dialog.getByLabel("Id", { exact: true }).fill("Wrong Id");
  await dialog.getByLabel("Timeout (optional)").fill("abc");
  for (const [button, saving] of [["Save", true], ["Test", false]] as const) {
    fake.refuse = refusal(prob("name", null, "An id has lower case letters."), urlProblem, {
      field: "options",
      key: "timeout",
      message: "The server's own sentence for the left out option",
    });
    await dialog.getByRole("button", { name: button }).click();
    for (const label of ["Id", "URL", "Timeout (optional)"]) {
      await expect(dialog.getByLabel(label, { exact: true })).toHaveAttribute("aria-invalid", "true");
    }
    await expect(dialog.getByRole("alert")).toHaveText("3 fields need a change.");
    await expect(dialog.getByLabel("Id", { exact: true })).toBeFocused();
    // The page's sentence stands for its own field.
    expect(await describedBy(dialog.getByLabel("Timeout (optional)"))).toBe("Timeout must be a whole number");
    const sent = fake.calls.filter((call) => call.method !== "GET").at(-1);
    expect(sent?.path).toBe("instances/check");
    expect(sent?.body?.["saving"]).toBe(saving);
    expect((sent?.body?.["instance"] as Record<string, unknown>)["options"]).toEqual({});
  }
  expect(fake.writes()).toHaveLength(0);
});

test("a check that cannot be made leaves the page's marks, with its sentence", async ({ page }) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = { status: 500, body: { error: "the check failed" } };
  await dialog.getByLabel("Timeout (optional)").fill("abc");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute("aria-invalid", "true");
  await expect(dialog.getByText("the check failed")).toBeVisible();
  expect(fake.writes()).toHaveLength(0);
});

test("the server marks a blank address, a wrong id and a blank key with the page's own fault", async ({
  page,
}) => {
  // Against the real server: nothing has an address, so nothing is sent to an app.
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Radarr", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Add Radarr" });
  await dialog.getByLabel("Id", { exact: true }).fill("Wrong Id");
  await dialog.getByRole("button", { name: "Save" }).click();
  for (const label of ["Id", "URL", "API key"]) {
    await expect(dialog.getByLabel(label, { exact: true })).toHaveAttribute("aria-invalid", "true");
  }
  await expect(dialog.getByLabel("Id", { exact: true })).toBeFocused();
  await expect(dialog.getByRole("alert")).toHaveText("3 fields need a change.");
});

test("a field changed while a slow check ran is not marked with the page's fault", async ({
  page,
}) => {
  const fake = new FakeInstances();
  const dialog = await open(page, fake);
  fake.refuse = refusal(prob("name", null, "An id has lower case letters."));
  const release = await held(fake);
  await dialog.getByLabel("URL").fill("");
  await dialog.getByLabel("Timeout (optional)").fill("abc");
  await dialog.getByRole("button", { name: "Save" }).click();
  await dialog.getByLabel("Timeout (optional)").fill("45");
  release();
  await expect(dialog.getByLabel("URL")).toHaveAttribute("aria-invalid", "true");
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute("aria-invalid", "false");
  await expect(dialog.getByText("Timeout must be a whole number")).toHaveCount(0);
});
