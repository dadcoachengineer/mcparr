// The interface's client for MCParr's /api/v1. Every path is relative to the page, so the
// interface works under any URL base. The CSRF token lives in memory only.

// A field of the instance form that a refusal is about: the field is ``name``, ``friendly_name``,
// ``url``, ``credential`` or ``options``, and the key a credential part or an option, where the
// server knows it (#558).
export interface FieldProblem {
  readonly field: string;
  readonly key: string | null;
  readonly message: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly retryAfter: number | null;
  // The form field a refusal is about, and a value the server offers in its place (#463).
  readonly field: string | null;
  readonly suggestion: string | null;
  // Every field the refusal is about, each with its sentence; empty for one that is about none.
  readonly problems: FieldProblem[] = [];
  // A word the server adds where the page must tell two refusals of one status apart: ``stale``
  // for a list that changed since the page read it (#464).
  readonly code: string | null;

  constructor(
    status: number,
    message: string,
    retryAfter: number | null,
    field: string | null = null,
    suggestion: string | null = null,
    code: string | null = null,
  ) {
    super(message);
    this.code = code;
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
    this.field = field;
    this.suggestion = suggestion;
  }
}

export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429 && error.retryAfter !== null) {
      return `${error.message} (in ${Math.ceil(error.retryAfter / 60)} min)`;
    }
    return error.message;
  }
  return "MCParr cannot be reached";
}

export interface Session {
  username: string;
  csrf_token: string;
}

export interface HealthMessage {
  key: string;
  // "info" is nothing to act on: what works as intended and is worth knowing.
  severity: "info" | "warning" | "error";
  message: string;
  // The time the condition ends, in seconds, where that is known.
  until?: number;
}

export interface SystemStatus {
  version: string;
  python: string;
  platform: string;
  data_directory: string;
  started_at: number;
  health: HealthMessage[];
  // Not null only while the server offers a change that can be made. The end of its time limit
  // as a Unix time, and the whole seconds to it by the server's clock; both null with no limit.
  changes: { until: number | null; seconds_left: number | null } | null;
}

export type LogLevel = "DEBUG" | "INFO" | "WARNING" | "ERROR" | "CRITICAL";

export interface LogRecord {
  id: number;
  time: number;
  level: LogLevel;
  logger: string;
  process: string;
  message: string;
}

export interface LogPage {
  records: LogRecord[];
  next_before: number | null;
}

let csrfToken: string | null = null;

// Told when a request is refused for want of a login: the session ended while the page was in use
// (it expired, or was ended elsewhere), so the page goes back to the login (#17). Not for the
// login itself, whose 401 is a wrong password, or for the session check, which asks exactly that.
let signedOut: (() => void) | null = null;
// How often a session began on this page. A refusal counts only for a request sent since the last
// time: an older one says nothing of the new session.
let logins = 0;
const ASKS_FOR_LOGIN = new Set(["login", "session"]);

export function whenSignedOut(handler: (() => void) | null): void {
  signedOut = handler;
}

function apiUrl(path: string): URL {
  return new URL(`api/v1/${path}`, document.baseURI);
}

type Method = "GET" | "POST" | "PUT" | "DELETE";

// Whether the last save was written and is not yet in force (the answer said ``applied: false``,
// #408, #530). Every save goes through ``request``, so no page has to remember to ask: the shell
// shows one note for it, and only a later save that is in force clears it.
let notApplied = false;
const notAppliedListeners = new Set<() => void>();

function setNotApplied(value: boolean): void {
  if (notApplied !== value) {
    notApplied = value;
    notAppliedListeners.forEach((listener) => listener());
  }
}

export function watchNotApplied(listener: () => void): () => void {
  notAppliedListeners.add(listener);
  return () => notAppliedListeners.delete(listener);
}

export function notAppliedNow(): boolean {
  return notApplied;
}

// Told after anything but a reading was answered: what the status says may have changed with it.
let saved: (() => void) | null = null;

export function whenSaved(tell: (() => void) | null): void {
  saved = tell;
}

// ``notice`` false for a save whose own dialog says it (the token's).
async function request<T>(
  method: Method,
  path: string,
  body?: object,
  notice = true,
  signal?: AbortSignal,
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && csrfToken !== null) {
    headers["X-CSRF-Token"] = csrfToken;
  }
  const init: RequestInit = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
  }
  if (signal !== undefined) {
    init.signal = signal;
  }
  const sentIn = logins;
  const response = await fetch(apiUrl(path), init);
  if (response.status === 204) {
    if (method !== "GET" && path !== "logout") {
      saved?.();
    }
    return undefined as T;
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const message =
      data !== null && typeof data === "object" && "error" in data && typeof data.error === "string"
        ? data.error
        : `request failed (${response.status})`;
    const retry = Number(response.headers.get("Retry-After"));
    if (response.status === 401 && !ASKS_FOR_LOGIN.has(path) && sentIn === logins) {
      csrfToken = null;
      signedOut?.();
    }
    const body = (data ?? {}) as Record<string, unknown>;
    const named = (key: string): string | null =>
      typeof body[key] === "string" ? body[key] : null;
    const refusal = new ApiError(
      response.status,
      message,
      Number.isFinite(retry) && retry > 0 ? retry : null,
      named("field"),
      named("suggestion"),
      named("code"),
    );
    if (Array.isArray(body["problems"])) {
      for (const item of body["problems"] as unknown[]) {
        const found = (item ?? {}) as Record<string, unknown>;
        if (
          typeof found["field"] === "string" &&
          typeof found["message"] === "string"
        ) {
          refusal.problems.push({
            field: found["field"],
            key: typeof found["key"] === "string" ? found["key"] : null,
            message: found["message"],
          });
        }
      }
    }
    throw refusal;
  }
  if (method !== "GET" && notice) {
    // Kept until an answer says ``applied: true``: a Test, a read or a move to another page does
    // not change what is in force. After a reload of the browser the page cannot know, and the
    // server's own health message for a refused reload says it (#408).
    const applied =
      data !== null && typeof data === "object" ? (data as { applied?: unknown }).applied : undefined;
    if (typeof applied === "boolean") {
      setNotApplied(!applied);
    }
  }
  if (method !== "GET" && !ASKS_FOR_LOGIN.has(path) && path !== "logout") {
    saved?.();
  }
  return data as T;
}

function remember(session: Session): Session {
  csrfToken = session.csrf_token;
  return session;
}

function loggedIn(session: Session): Session {
  logins += 1;
  return remember(session);
}

export async function currentSession(): Promise<Session | null> {
  try {
    return remember(await request<Session>("GET", "session"));
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      csrfToken = null;
      return null;
    }
    throw error;
  }
}

export async function setupRequired(): Promise<boolean> {
  try {
    await request<{ setup_required: boolean }>("GET", "setup");
    return true;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      return false;
    }
    throw error;
  }
}

export async function setup(token: string, username: string, password: string): Promise<Session> {
  return loggedIn(await request<Session>("POST", "setup", { token, username, password }));
}

export async function login(username: string, password: string): Promise<Session> {
  return loggedIn(await request<Session>("POST", "login", { username, password }));
}

export async function logout(): Promise<void> {
  await request<undefined>("POST", "logout");
  csrfToken = null;
}

// Whether an answer is a whole status: a body that was cut off, or is something else, is not.
function isStatus(value: unknown): value is SystemStatus {
  const found = (value ?? {}) as Record<string, unknown>;
  const changes = found["changes"];
  return (
    ["version", "python", "platform", "data_directory"].every(
      (key) => typeof found[key] === "string",
    ) &&
    typeof found["started_at"] === "number" &&
    Array.isArray(found["health"]) &&
    found["health"].every((one) => typeof one === "object" && one !== null) &&
    // A server from before the line has no ``changes``.
    (changes === undefined ||
      changes === null ||
      (typeof changes === "object" && "seconds_left" in changes))
  );
}

export async function systemStatus(): Promise<SystemStatus> {
  const found = await request<unknown>("GET", "system/status");
  if (!isStatus(found)) {
    throw new Error("the answer is not a status");
  }
  return found;
}

export function systemLogs(level: LogLevel, before: number | null): Promise<LogPage> {
  const query = new URLSearchParams({ level, limit: "100" });
  if (before !== null) {
    query.set("before", String(before));
  }
  return request<LogPage>("GET", `system/logs?${query.toString()}`);
}

// --- Home and the state of each instance (#460, #462).

export type StateName =
  | "ok"
  | "unreachable"
  | "refused"
  | "error"
  | "not_confirmed"
  | "disabled"
  | "files"
  | "checking"
  // Made by the page, not the server: it asked until the last try and the app had not answered.
  | "late";

export interface StateRow {
  instance: string;
  // The friendly name as a page shows it (#468), or null.
  label?: string | null;
  kind: string;
  app: string;
  // A neutral icon's name from the server's one list of apps; the interface draws a box for a
  // name it does not know.
  icon: string;
  group: string;
  group_rank: number;
  state: StateName;
  version: string | null;
  detail: string | null;
  // How long the app took to answer, in milliseconds; null where nothing was sent.
  ms: number | null;
  // What the app reports about itself, counted in full; null where it keeps no list or is not ok.
  reports: { read: boolean; errors: number; warnings: number } | null;
  // Set by the page for an app that has not answered this run: what the last run said, and when.
  // It is shown as old and never counted as an answer.
  before?: { state: StateName; at: number | null };
}

// A warning an app gives of itself (#450): the app it is about, a short name for the check, and
// the sentence. The list may be empty.
export interface AppWarning {
  instance: string | null;
  check: string;
  severity: "warning" | "error";
  message: string;
  // The tool that shows the app's whole list, and how many more the app has than are listed.
  see?: string;
  more?: string;
}

// A note that an instance works but one of its tools cannot yet, for want of an option (#479). It
// is no state of the app and no warning of it.
export interface SetupNote {
  instance: string;
  tool: string;
  option: string;
  message: string;
}

export interface States {
  // False while some apps have not answered yet: ask again in a moment.
  complete: boolean;
  checked_at: number | null;
  instances: StateRow[];
  warnings: AppWarning[];
  setup: SetupNote[];
}

export function states(refresh: boolean): Promise<States> {
  return request<States>("GET", refresh ? "states?refresh=1" : "states");
}

export interface HomeData {
  error?: string;
  mcp?: {
    path: string;
    enabled: boolean;
    token_set: boolean;
    token_tag?: string | null;
    // Counts only, no name. Null, which is not zero, where the token file cannot be read (#464).
    tokens?: { count: number; expiring: number; expired: number } | null;
  };
  // The friendly names of the instances, by id (#468).
  labels?: Record<string, string>;
  activity: {
    calls_24h: number;
    failed_24h: number;
    clients: { client: string; last: number }[];
    failures: {
      id: number;
      time: number;
      client: string;
      tool: string;
      instance: string | null;
      outcome: string;
      reason: string | null;
    }[];
  };
  tools?: { on: number; total: number };
  // The text for an assistant's own prompt: the server's, kept in one place.
  instructions?: string;
  masking?: { kind: string; title: string; shown: string[] }[];
  log_export?: { destinations: number; enabled: number };
}

export function home(): Promise<HomeData> {
  return request<HomeData>("GET", "home");
}

// --- instances (PRD section 7): forms come from each kind's schema.

export interface JsonSchema {
  type?: string;
  title?: string;
  description?: string;
  default?: unknown;
  enum?: unknown[];
  properties?: Record<string, JsonSchema>;
  required?: string[];
  anyOf?: JsonSchema[];
  allOf?: JsonSchema[];
  $ref?: string;
  $defs?: Record<string, JsonSchema>;
  items?: JsonSchema;
  // A field the form shows only with the advanced setting on.
  "x-advanced"?: boolean;
  // For a list of records: what the button that adds a row says.
  "x-add"?: string;
  minimum?: number;
  maximum?: number;
}

export interface CredentialPart {
  name: string;
  // The part's name for a person, such as "API key".
  label: string;
  required: boolean;
  // False for a user name, which is shown as typed; every other part is masked.
  secret: boolean;
}

export interface Kind {
  name: string;
  // The app's own name, its group in the kind picker (shown in group_rank order), and other names
  // it covers.
  title: string;
  // A neutral icon's name, from the one list of apps.
  icon: string;
  group: string;
  group_rank: number;
  also: string[];
  // A line of advice about the address, shown under the URL field.
  url_note: string | null;
  url_required: boolean;
  credential_parts: CredentialPart[];
  // The ways the credential can be given, each a set of parts; an instance gives exactly one.
  alternatives?: string[][];
  options: JsonSchema;
  // The options that are lists of names the app can list, chosen from checkboxes (#503).
  choices?: string[];
  testable: boolean;
}

export type FileFormat = "raw" | "dotenv" | "yaml";

// What the server shows of a credential source: a stored value only as set or not.
export type SourceView =
  | { source: "stored"; set: boolean }
  | { source: "env"; env: string }
  | { source: "file"; file: string; format: FileFormat; key: string | null };

export interface Instance {
  kind: string;
  // The app's proper name ("Calibre-Web"), from the one list (#463).
  app: string;
  name: string;
  // What its operator calls it (#468): as written, for the form; and as a page shows it, masked.
  friendly_name?: string | null;
  // The saved name holds a stored password or key (written by hand): the form gets none.
  friendly_name_hidden?: boolean;
  label?: string | null;
  url: string | null;
  enabled: boolean;
  credential: Record<string, SourceView>;
  options: Record<string, unknown>;
  confirmed: boolean;
}

export interface InstanceList {
  revision: string | null;
  error?: string;
  instances: Instance[];
}

// What the form sends. A stored value is sent only when the administrator types a new one.
export type SourceDraft =
  | { source: "stored"; value?: string }
  | { source: "env"; env: string }
  | { source: "file"; file: string; format: FileFormat; key?: string };

export interface InstanceDraft {
  kind: string;
  name: string;
  friendly_name?: string;
  url?: string;
  enabled: boolean;
  credential: Record<string, SourceDraft>;
  options: Record<string, unknown>;
}

export interface TestResult {
  state: "ok" | "error" | "unexpected";
  version: string | null;
  detail: string | null;
  // The word Activity records for the same failure (#421); null where there was none.
  reason?: string | null;
  // The credential's login was rejected before, so MCParr sends it no more (R1) unless the
  // administrator asks for one more try, with the button of its own.
  login_withheld?: boolean;
}

// What a name may have, in the server's words: the rule is the server's, never written here.
let nameRuleText = "";

export function nameRule(): string {
  return nameRuleText;
}

export async function kinds(): Promise<Kind[]> {
  const answer = await request<{ kinds: Kind[]; name_rule?: string }>("GET", "kinds");
  nameRuleText = answer.name_rule ?? nameRuleText;
  return answer.kinds;
}

export function instances(): Promise<InstanceList> {
  return request<InstanceList>("GET", "instances");
}

export function saveInstance(
  original: string | null,
  revision: string,
  instance: InstanceDraft,
): Promise<{ revision: string; instance: Instance }> {
  const body = { revision, instance };
  return original === null
    ? request("POST", "instances", body)
    : request("PUT", `instances/${encodeURIComponent(original)}`, body);
}

export function deleteInstance(name: string, revision: string): Promise<{ revision: string }> {
  return request("DELETE", `instances/${encodeURIComponent(name)}`, { revision });
}

// Confirms the saved address for the instance's credentials: the act that lets MCParr send a
// credential to an address changed by hand in config.yaml.
export function confirmInstance(name: string, revision: string): Promise<{ instance: Instance }> {
  return request("POST", `instances/${encodeURIComponent(name)}/confirm`, { revision });
}

// The names an option of a saved instance can be chosen from, read from the app now (#503). Where
// they cannot be read, `names` is null and `error` says why.
export interface ChoiceItem {
  name: string;
  // Runs an app MCParr knows (the server decides), and is not running.
  media: boolean;
  stopped: boolean;
}

// What a check of one container's log found: counts, and nothing from the log (#480).
export interface LogCheckResult {
  lines_read: number;
  lines_asked: number;
  lines_checked: number;
  lines_available: number;
  // Why the check stopped before the oldest line: its time or its budget; null if it did not.
  stopped: "time" | "size" | null;
  tracker_links: number;
  links_with_login: number;
  emails: number;
  addresses: number;
  other_values: number;
  // Places where the log itself already says [REDACTED]: not in the counts.
  already_hidden: number;
}

export function checkLog(
  name: string,
  container: string,
): Promise<LogCheckResult> {
  return request<LogCheckResult>(
    "POST",
    `instances/${encodeURIComponent(name)}/log-check`,
    {
      container,
    },
  );
}

export interface Choices {
  names: string[] | null;
  items?: ChoiceItem[];
  reason?: string;
  error?: string;
}

export function instanceChoices(name: string, option: string): Promise<Choices> {
  return request<Choices>(
    "GET",
    `instances/${encodeURIComponent(name)}/choices/${encodeURIComponent(option)}`,
  );
}

// What a Save or a Test of this draft would refuse at its fields; nothing is written or sent to
// an app. Asked where the form holds a value it cannot send (#619).
export function checkInstance(
  instance: InstanceDraft,
  original: string | null,
  saving: boolean,
): Promise<object> {
  const body: Record<string, unknown> = { instance, saving };
  if (original !== null) {
    body["original"] = original;
  }
  return request("POST", "instances/check", body);
}

export function testInstance(
  instance: InstanceDraft,
  original: string | null,
  retryLogin = false,
): Promise<TestResult> {
  const body: Record<string, unknown> = { instance };
  if (original !== null) {
    body["original"] = original;
  }
  if (retryLogin) {
    body["retry_login"] = true;
  }
  return request("POST", "instances/test", body);
}

// --- tools (PRD section 7): the allowlist switches and the R1 list, read-only.

export interface RequestView {
  kind: string;
  name: string;
  method: string;
  path: string;
  fixed_query: Record<string, string>;
  free_query: string[];
  // Query parameters that carry the credential, on any request of this service (#23).
  auth_query: string[];
  body: "none" | "json" | "form";
  fixed_body: Record<string, unknown>;
  free_body: string[];
  empty_arrays: string[];
  fixed_arrays: Record<string, Record<string, unknown>[]>;
  // A pinned JSON body (a JSON-RPC API): a free place shows as {free, type, ...}. Null if none.
  json_body: Record<string, unknown> | null;
  // Form fields that carry the credential, on a rule that takes it.
  auth_body: string[];
}

export type Switch = "enabled" | "disabled";

export interface ToolView {
  name: string;
  title: string;
  description: string;
  service: string;
  // The service's proper name, from the one list (#463).
  service_title: string;
  enabled: boolean;
  override: Switch | null;
  has_instance: boolean;
  requests: RequestView[];
  // A tool with no request to send reads files (#463).
  reads_file: boolean;
}

export function dropUnknownOverrides(revision: string, names: string[]): Promise<unknown> {
  return request<unknown>("POST", "tools/drop-unknown", { revision, names });
}

// --- activity: every tool call, its arguments already redacted by the server.

export interface ActivityEntry {
  id: number;
  time: number;
  client: string;
  tool: string;
  instance: string | null;
  arguments: string;
  outcome: string;
  duration_ms: number;
  result_bytes: number;
  // How the call came (#324): "stdio" or "http"; null for a call recorded before it was kept.
  transport: string | null;
  // Over HTTP, the client's address after server.trusted_proxies.
  address: string | null;
  // The kinds of value the call's service showed beyond its defaults (#333), as a comma list;
  // null where it showed none.
  masking_shown: string | null;
  // Why a failed call failed (#421): one word of MCParr's own, never an app's text; null for a
  // call that did not fail, and for a call recorded before it was kept.
  reason: string | null;
  // The bearer token an HTTP call came with (#464): its id, and the name it had at the call. Null
  // over stdio and for a call recorded before they were kept.
  token: string | null;
  token_name: string | null;
}

export type ActivityFilter = "tool" | "instance" | "outcome" | "reason" | "token";

export interface ActivityPage {
  entries: ActivityEntry[];
  next_before: number | null;
  values: Record<ActivityFilter, string[]>;
  // The friendly names of the instances there are now, by id (#468).
  labels?: Record<string, string>;
  // What each token id is called now, or by its last name and "(revoked)" (#464).
  token_labels?: Record<string, string>;
}

export function activity(
  filters: Partial<Record<ActivityFilter, string>>,
  before: number | null,
): Promise<ActivityPage> {
  const query = new URLSearchParams({ limit: "100" });
  for (const [name, value] of Object.entries(filters)) {
    if (value !== undefined && value !== "") {
      query.set(name, value);
    }
  }
  if (before !== null) {
    query.set("before", String(before));
  }
  return request<ActivityPage>("GET", `activity?${query.toString()}`);
}

// --- settings, general: the server section of config.yaml, the bearer token and the login. Only a
// change of the username or the password sends the administrator's password again.

export type ServerLogLevel = "debug" | "info" | "warning" | "error";

export interface ServerSettings {
  bind: string;
  port: number;
  url_base: string;
  allowed_hosts: string[] | null;
  allowed_origins: string[] | null;
  trusted_proxies: string[];
  http_transport: { enabled: boolean };
  log_level: ServerLogLevel;
  activity_retention_days: number;
  log_retention_days: number;
  changed_credentials_held_days: number;
  keep_snapshots: boolean;
}

export interface Allowlist {
  values: string[];
  source: "environment" | "config" | "default";
}

export interface Bind {
  value: string;
  source: "environment" | "config" | "default";
}

export interface GeneralSettings {
  revision: string | null;
  error?: string;
  server?: ServerSettings;
  effective?:
    | { allowed_hosts: Allowlist; allowed_origins: Allowlist; bind?: Bind }
    | { error: string };
  restart_fields?: string[];
  token_set?: boolean;
  username?: string | null;
}

export function generalSettings(): Promise<GeneralSettings> {
  return request<GeneralSettings>("GET", "settings/general");
}

// What a Save of these settings would refuse; nothing is written (#619).
export function checkGeneralSettings(server: ServerSettings): Promise<object> {
  return request("POST", "settings/general/check", { server });
}

export function saveGeneralSettings(
  revision: string,
  server: ServerSettings,
): Promise<GeneralSettings> {
  return request<GeneralSettings>("PUT", "settings/general", { revision, server });
}

// --- settings, access: the bearer tokens (#464). A change names the revision of the list it was
// drawn from: a list that changed meanwhile is a 409 with the code ``stale`` and nothing is
// written; a name in use is a 409 with no code.

export type TokenExpiry = "never" | "30d" | "90d" | "1y" | string;

export interface TokenInfo {
  id: string;
  name: string;
  // Null for the token made before tokens had names, whose time is not known.
  made: number | null;
  expires: number | null;
  last_used: number | null;
  // False where the use could not be read: a null ``last_used`` is then not "never used".
  last_used_known?: boolean;
  state: "active" | "expiring" | "expired";
  // From Activity. Null is not known, not none.
  last_client: string | null;
  last_address: string | null;
  open_sessions: number | null;
  // How far the token may go: ``read`` allows no change.
  tier: Tier;
  // True where tokens.json holds a level for it that is not taken.
  tier_fault?: boolean;
}

export type Tier = "read" | "local" | "external" | "indexer" | "destructive";

// A level a token can be given here, and the changes it allows.
export interface TierLevel {
  tier: Tier;
  actions: string[];
}

export interface TokenList {
  // The levels the changes of this version need; only ``read`` where it has none.
  levels?: TierLevel[];
  revision: string;
  max: number;
  tokens: TokenInfo[];
  // False where the change is written and not yet in force in this process.
  applied?: boolean;
}

// The answer to making a token: the value is in this answer only. The list is left out
// (``list_unavailable``) where it could not be read after the write; the token is made all the same.
export interface MadeToken extends Partial<TokenList> {
  token: string;
  name: string;
  list_unavailable?: boolean;
}

export function tokenList(): Promise<TokenList> {
  return request<TokenList>("GET", "settings/tokens");
}

// The token comes back once, in this answer only.
export function makeToken(
  name: string,
  expires: TokenExpiry,
  tier: Tier,
  revision: string,
): Promise<MadeToken> {
  return request<MadeToken>("POST", "settings/tokens", { name, expires, tier, revision }, false);
}

export function renameToken(name: string, to: string, revision: string): Promise<TokenList> {
  return request<TokenList>(
    "PUT",
    `settings/tokens/${encodeURIComponent(name)}`,
    { name: to, revision },
    false,
  );
}

export function setTokenTier(name: string, tier: Tier, revision: string): Promise<TokenList> {
  return request<TokenList>("PUT", `settings/tokens/${encodeURIComponent(name)}/tier`, {
    tier,
    revision,
  });
}

export function revokeToken(name: string, revision: string): Promise<TokenList> {
  return request<TokenList>(
    "DELETE",
    `settings/tokens/${encodeURIComponent(name)}`,
    { revision },
    false,
  );
}

// Every other session ends; this one goes on with a new session id and CSRF token.
export async function changeLogin(
  username: string,
  newPassword: string | null,
  password: string,
): Promise<Session> {
  const body: Record<string, string> = { username, password };
  if (newPassword !== null) {
    body["new_password"] = newPassword;
  }
  return loggedIn(await request<Session>("PUT", "settings/login", body));
}

// --- settings, logging: the syslog destinations the logs are exported to (PRD section 8).

export type SyslogTransport = "udp" | "tcp" | "tls";
export type Framing = "newline" | "octet-counting";
export type SyslogFormat = "rfc5424" | "rfc3164";
export type MessageFormat = "json" | "text";

export interface LogDestination {
  name: string;
  enabled: boolean;
  host: string;
  port: number | null;
  transport: SyslogTransport;
  framing: Framing;
  format: SyslogFormat;
  message: MessageFormat;
  facility: string;
  hostname: string | null;
  app_log: boolean;
  activity: boolean;
  max_bytes: number;
  tls_verify: boolean;
  tls_ca_file: string | null;
}

export interface ExportHealth {
  destination: string;
  severity: "warning" | "error";
  message: string;
}

export interface LoggingSettings {
  revision: string | null;
  error?: string;
  destinations: LogDestination[];
  health?: ExportHealth[];
}

export function loggingSettings(): Promise<LoggingSettings> {
  return request<LoggingSettings>("GET", "settings/logging");
}

export function saveLoggingSettings(
  revision: string,
  destinations: LogDestination[],
): Promise<LoggingSettings> {
  return request<LoggingSettings>("PUT", "settings/logging", { revision, destinations });
}

export function testLogDestination(
  destination: LogDestination,
): Promise<{ ok: boolean; error?: string }> {
  return request("POST", "settings/logging/test", { destination });
}

// --- settings, masking: which kinds of value each service shows the assistant (#333).

export type MaskState = "show" | "mask";

export interface MaskingValue {
  kind: string;
  title: string;
  covers: string;
  // What the assistant would see, in the words of the warning ("IP addresses and host names").
  what: string;
  note: string | null;
  default: MaskState;
  current: MaskState;
}

export interface MaskingService {
  kind: string;
  title: string;
  instances: number;
  // Whether its results can hold any kind of value that a setting covers.
  has_values: boolean;
  values: MaskingValue[];
}

// Something in config.yaml's masking section, and what Save does with it.
export interface MaskingProblem {
  code: string;
  service: string | null;
  kind: string | null;
  text: string;
  fate: "kept" | "replaced" | "removed";
}

export interface MaskingChange {
  time: number;
  service: string;
  service_title: string;
  kind: string;
  kind_title: string;
  from: "shown" | "masked";
  to: "shown" | "masked";
  by: string;
  source: "web" | "file";
  notes: string[];
}

export interface MaskingChanges {
  // How many changes the log holds, and the id to ask for the next older page with (null at the end).
  total: number;
  next_before: number | null;
  changes: MaskingChange[];
}

// --- tools and masking, one page (#461): every app with its tools and kinds of value, one save.

export interface AppView extends MaskingService {
  tools: ToolView[];
}

export interface AppsView {
  revision: string | null;
  // Only in the answer to a save: false when the change is saved and not yet applied (#408).
  applied?: boolean;
  error?: string;
  // When config.yaml's only problem is switches for tools this MCParr does not have: their names,
  // and the revision of config.yaml they were read from.
  unknown_overrides?: string[];
  config_revision?: string;
  default?: Switch;
  apps: AppView[];
  // The tools that read several apps at once and belong to none.
  shared: ToolView[];
  problems: MaskingProblem[];
}

// What a save sends: the part that changed, or both. The server writes both or neither.
export interface AppsSave {
  tools?: { default: Switch; overrides: Record<string, Switch> };
  services?: Record<string, Record<string, MaskState>>;
}

export function apps(): Promise<AppsView> {
  return request<AppsView>("GET", "apps");
}

export function saveApps(revision: string, parts: AppsSave): Promise<AppsView> {
  return request<AppsView>("PUT", "apps", { revision, ...parts });
}

export function maskingChanges(limit: number, before?: number): Promise<MaskingChanges> {
  const older = before === undefined ? "" : `&before=${before}`;
  return request<MaskingChanges>("GET", `settings/masking/changes?limit=${limit}${older}`);
}

// Lookup (#333, 4h): what a numbered marker stands for.
export type LookupStatus = "found" | "gone" | "before" | "never";

export interface LookupResult {
  marker: string;
  kind: string;
  kind_label: string;
  number: number;
  status: LookupStatus;
  // Only with status "found".
  value?: string;
  services?: string[];
  given_at?: number;
  given_by?: string;
  last_seen?: number;
  last_seen_by?: string;
  // The value holds letters of another script that can look like Latin ones.
  mixed_script?: boolean;
}

export interface LookupPage {
  // False where this process has no numbers at all.
  available: boolean;
  // When the server's numbering began: every number it gave is from after this.
  started_at: number | null;
  // Values held now, and the highest number given so far, by kind.
  counts: Record<string, number>;
  given: Record<string, number>;
  // The highest number of each kind given before this run of the server began.
  before: Record<string, number>;
  // False where the highest numbers could not be stored or read: they may begin again.
  kept: boolean;
  limits: { per_kind: number; length: number; markers: number; text: number };
  kinds: Record<string, string>;
}

export interface LookupAnswer extends LookupPage {
  results: LookupResult[];
  // How many markers past the limit were not looked up.
  more: number;
  // The text held a plain marker, [REDACTED] or [REDACTED-IP], with no number.
  plain: boolean;
  // The text held a form that exists only inside MCParr during a call.
  internal: boolean;
  // A sentence held a form that is not MCParr's own marker: it was not looked up.
  foreign: boolean;
  asked: number;
}

export function lookupPage(): Promise<LookupPage> {
  return request<LookupPage>("GET", "lookup");
}

// A POST, so that what is pasted is in no URL and no access log. It changes nothing.
export function lookupMarkers(text: string): Promise<LookupAnswer> {
  return request<LookupAnswer>("POST", "lookup", { text });
}

// --- settings, changes: what an assistant may change. Off until switched on. The page is given
// the switches and numbers, and sends back only what was changed on it.

export interface ChangeAction {
  name: string;
  title: string;
  sentence: string;
  class: string;
  asks_a_person: boolean;
  // "when X, or when Y": when a person is asked although the assistant confirms; else null.
  asks_anyway: string | null;
  // Its second choice under Who confirms is that nobody is asked.
  at_once: boolean;
  // The action's own switch as config.yaml has it, and whether the running server offers it.
  on: boolean;
  in_force: boolean;
}

export interface ChangeInstance {
  name: string;
  label: string;
  app: string;
  enabled: boolean;
  // The switch of each kind of change, as config.yaml has it.
  classes: Record<string, boolean>;
  actions: ChangeAction[];
}

export type ChangeConfirmer = "person" | "model";

// Who confirms one change, for every instance. Listed only for a change that may be delegated.
export interface ChangeChoice {
  name: string;
  title: string;
  app: string;
  confirmer: ChangeConfirmer;
  // As ChangeAction.asks_anyway.
  asks_anyway: string | null;
  // Where "model" means that nobody is asked: what the row says under that choice, and whether
  // the limits make MCParr ask all the same. Null where it means that the assistant confirms.
  at_once: { asks: boolean; line: string } | null;
}

export interface ChangeLimit {
  key: string;
  value: number | null;
  state: "default" | "set" | "off" | "unreadable";
  // What is taken from the file: the strictest where it cannot be read, null for no limit.
  in_force: number | null;
  default: number;
  min: number;
  max: number;
}

// What the running server does, which is not always what config.yaml says.
export interface ChangeRunning {
  // The actions it offers to a token whose level allows them; null where this process runs no
  // server.
  offered: { title: string; instances: string[] }[] | null;
  // False where the writes section or the instances in config.yaml are not what it runs.
  file_in_force: boolean;
  journal_locked: boolean;
  // A change of these settings waits to be recorded, which MCParr tries again by itself.
  record_waiting: boolean;
  // It does not hold the right to make changes, which one server of a data folder has.
  no_lease: boolean;
  // The time the pause after a restored backup ends, in seconds, or null where there is none.
  paused_until: number | null;
}

// The lists of tags, as config.yaml has them: given only where an app set up here has a change
// that reads them.
export interface ChangeTags {
  apps: string[];
  // The changes that read these lists.
  actions: string[];
  // False where config.yaml holds them in a way that cannot be read: then every tag is protected.
  readable: boolean;
  allowed: string[];
  protected: string[];
  // Saved names under allowed that hold a stored user name, as written or as an app stores them.
  // A change that writes one so is refused; with other capitals it can pass in an arr.
  refused?: string[];
}

export type ContainerList = "restartable" | "safe_to_bounce" | "essential";

// A media server, with the containers of one Docker instance that are tied to it.
export interface ChangeMedia {
  name: string;
  label: string;
  enabled: boolean;
  containers: string[];
}

// The lists of containers of one instance, as config.yaml has them.
export interface ChangeContainers extends Record<ContainerList, string[]> {
  // As ChangeTags.refused, of the names under restartable.
  refused?: string[];
  name: string;
  label: string;
  app: string;
  enabled: boolean;
  // False where they cannot be read: then nothing is restarted.
  readable: boolean;
  // The changes that restart.
  actions: string[];
  // The names the instance's own proxy goes by, in lower case: never restarted.
  proxy: string[];
  // The changes that restart here and that the owner may give to the assistant.
  restart_actions: string[];
  // One for each Plex, Jellyfin and Emby instance.
  media: ChangeMedia[];
  // Containers tied to a media server MCParr does not have: never restarted.
  media_broken: string[];
}

export interface ChangeSettings extends ChangeRunning {
  revision: string | null;
  error?: string;
  has_actions: boolean;
  // Allow changes as config.yaml has it, but off where its time limit keeps it off.
  enabled: boolean;
  // The end of the time limit, a UTC time, whether or not it has passed; null where none.
  enabled_until: string | null;
  // The whole seconds to it by the server's clock, 0 once it has passed; null where none.
  seconds_left: number | null;
  time_limit_ended: boolean;
  instances: ChangeInstance[];
  confirmers: ChangeChoice[];
  // True where config.yaml holds a confirmer that cannot be read: a person confirms everything.
  all_person: boolean;
  limits: ChangeLimit[];
  problems: string[];
  tags?: ChangeTags;
  containers?: ChangeContainers[];
  // With either: how the server folds a character to compare two names (str.casefold).
  fold?: Record<string, string>;
  // Tokens with a level above read; null where the tokens cannot be read.
  tokens_allowed: number | null;
  // A search or an approval is switched on and no token in use has a level that allows it.
  search_token_missing: boolean;
  applied?: boolean;
}

export interface ChangePatch {
  enabled?: boolean;
  // With enabled: true, how long it is on for, in seconds; null for no limit.
  duration?: number | null;
  instances?: Record<
    string,
    { classes?: Record<string, boolean>; actions?: Record<string, boolean> }
  >;
  limits?: Record<string, number>;
  confirmers?: Record<string, ChangeConfirmer>;
  tags?: Partial<Record<"allowed" | "protected", string[]>>;
  containers?: Record<
    string,
    Partial<Record<ContainerList, string[]>> & {
      // By media server, the containers of each edited row; under "" the broken ties that stay.
      media_servers?: Record<string, string[]>;
    }
  >;
}

export function changeSettings(signal?: AbortSignal): Promise<ChangeSettings> {
  return request<ChangeSettings>("GET", "settings/writes", undefined, true, signal);
}

export function saveChangeSettings(
  revision: string,
  changes: ChangePatch,
): Promise<ChangeSettings> {
  return request<ChangeSettings>("PUT", "settings/writes", { revision, changes });
}

// --- the journal: each change and each change of what may be changed, with its steps.

export interface JournalStep {
  time: number | null;
  event: string;
  outcome: string | null;
  token_id: string | null;
  token: string | null;
  tier: string | null;
  client: string | null;
  address: string | null;
  tool: string | null;
  // The action's title, where this build has the tool.
  title: string | null;
  instance: string | null;
  class: string | null;
  target: string | null;
  plan: string | null;
  confirmed_by: string | null;
  latency_ms: number | null;
  status: number | null;
  detail: string | null;
}

export interface JournalEntry {
  id: number;
  attempt: string | null;
  needs_look: boolean;
  steps: JournalStep[];
}

export type JournalProblem = "restored" | "broken" | "no_key" | "clock" | "unreadable";

export interface JournalPage {
  entries: JournalEntry[];
  next_before: number | null;
  events: string[];
  to_look_at: boolean;
  labels: Record<string, string>;
  // What the Changes page calls each instance, and each change this build has.
  names: Record<string, string>;
  actions: Record<string, { title: string; app: string; class: string; at_once: boolean }>;
  state: { kind: JournalProblem; revision?: string } | null;
  prune_held: string | null;
}

export interface JournalCheck {
  rows: number;
  removed: number;
  problem: JournalProblem | null;
  bad_row: number | null;
}

export function journal(
  event: string,
  attention: boolean,
  before: number | null,
): Promise<JournalPage> {
  const query = new URLSearchParams();
  if (event !== "") {
    query.set("event", event);
  }
  if (attention) {
    query.set("attention", "1");
  }
  if (before !== null) {
    query.set("before", String(before));
  }
  const text = query.toString();
  return request<JournalPage>("GET", text === "" ? "journal" : `journal?${text}`);
}

export function checkJournal(): Promise<JournalCheck> {
  return request<JournalCheck>("POST", "journal/verify", {});
}

export function reviewChange(attempt: string): Promise<unknown> {
  return request("POST", "journal/review", { attempt });
}

export function acknowledgeRestore(revision: string): Promise<unknown> {
  return request("POST", "journal/restored", { revision });
}

export function removeOldEntries(): Promise<{ removed: number }> {
  return request("POST", "journal/remove-old", {});
}
