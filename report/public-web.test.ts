import { afterEach, expect, test } from "bun:test";
import {
  mkdtempSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { readBenchmarkArm, summarizeArm } from "./results";
import {
  publicWebStats,
  reviewFlags,
  summarizePairs,
  summarizePublicWeb,
} from "./public-web";
import { signTest, wilson } from "./stats";
import { renderMarkdown } from "./report";
import { buildExperimentEvents } from "./publish-braintrust";

const dirs: string[] = [];
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true });
});

function fixture() {
  const dir = mkdtempSync(join(tmpdir(), "public-web-report-"));
  dirs.push(dir);
  const json = (path: string, data: unknown) => {
    mkdirSync(join(path, ".."), { recursive: true });
    writeFileSync(path, JSON.stringify(data));
  };
  json(join(dir, "config.json"), { job_name: "public-web" });
  json(join(dir, "result.json"), {
    n_total_trials: 4,
    stats: { n_completed_trials: 2, n_errored_trials: 1 },
  });
  for (const [index, reward, duration] of [
    [1, 1, 20],
    [2, 0, 40],
    [3, 0, 0],
  ]) {
    json(join(dir, `trial-${index}/result.json`), {
      id: `trial-${index}`,
      task_name: "public-web/example",
      source: "public-web",
      config: {
        agent: {
          name: "codex",
          model_name: "model",
          kwargs: { version: "pinned" },
        },
      },
      verifier_result: {
        rewards: {
          reward,
          finalized: 1,
          page_verified: reward,
          webmcp_invoked: 1,
          kernel_mcp_valid: index === 2 ? 0 : 1,
          call_rejected: index === 1 ? 1 : 0,
          outcome_blocked: index === 2 ? 1 : 0,
          page_unverifiable: 0,
        },
      },
      exception_info: index === 3 ? { type: "SetupError" } : undefined,
      started_at: "2026-01-01T00:00:00Z",
      finished_at: "2026-01-01T00:10:00Z",
      step_results:
        index === 3
          ? []
          : [
              {
                agent_execution: {
                  started_at: "2026-01-01T00:01:00Z",
                  finished_at: `2026-01-01T00:01:${duration}Z`,
                },
                agent_result: {
                  n_input_tokens: 1000,
                  n_cache_tokens: 200,
                  n_output_tokens: 100,
                  cost_usd: index === 1 ? 0.25 : undefined,
                },
              },
            ],
    });
    json(join(dir, `trial-${index}/steps/run/verifier/source.json`), {
      sha: "a".repeat(40),
      grading: "end state",
    });
    json(
      join(dir, `trial-${index}/steps/run/verifier/kernel-mcp-result.json`),
      {
        browser_calls: index === 3 ? 0 : 7,
        kernel_mcp_server_sha: "b".repeat(40),
      },
    );
  }
  return dir;
}

test("public-web reports agent time, tokens, graded outcomes and pricing coverage", () => {
  const arm = readBenchmarkArm({ name: "control", path: fixture() });
  const stats = publicWebStats(arm.trials);
  expect(stats).toMatchObject({
    recorded: 3,
    passes: 1,
    passesByGrading: [{ grading: "end state", passes: 1, recorded: 3 }],
    pageVerified: 1,
    toolsetChecked: 3,
    toolsetValid: 2,
    rejectedCallTrials: 1,
    checked: { passes: 1, recorded: 3 },
    formatOnly: { passes: 0, recorded: 0 },
    stops: [
      { reason: "blocked", count: 1 },
      { reason: "errored (SetupError)", count: 1 },
    ],
    medianCalls: 7,
    medianAgentMs: 30000,
    medianPassedAgentMs: 20000,
    medianInputTokens: 1000,
    medianCacheTokens: 200,
    medianOutputTokens: 100,
    recordedCostUsd: 0.25,
    pricedTrials: 1,
  });
  // Browser calls come from the proxy's log; the trajectory's own count is left as it is.
  const first = arm.trials.find((trial) => trial.id === "trial-1")?.metrics;
  expect(first?.browserCalls).toBe(7);
  expect(first?.toolCalls).toBeUndefined();
  expect(
    arm.trials.find((trial) => trial.id === "trial-1")?.sourceRevision,
  ).toBe("a".repeat(40));
  expect(
    buildExperimentEvents([arm], "public-web-test").some(
      (event) =>
        event.metadata?.sourceRevision === "a".repeat(40) &&
        event.metadata?.taskGrading === "end state",
    ),
  ).toBe(true);
  const summaries = summarizePublicWeb([arm]);
  expect(summaries[0].intended).toBe(4);
  expect(summaries[0].tasks[0]).toMatchObject({
    task: "example",
    recorded: 3,
    passes: 1,
    grading: ["end state"],
  });
  const report = renderMarkdown(
    "public-web",
    [summarizeArm(arm)],
    undefined,
    {},
    [arm],
  );
  // This legacy job has no task plan to classify its missing trial.
  expect(report).toContain(
    "| 3/4 | — | — | end state 1/? · unknown 0/? | blocked 1 · errored (SetupError) 1 | 0 |",
  );
  expect(report).toContain(
    "| control | 3 | 2/3 | 1 | 0 / 0 | 0 / 0 | 0 | 30s |",
  );
  expect(report).toContain(
    "| end state | — | blocked 1 · errored (SetupError) 1 | 30s |",
  );
  expect(report).toContain("30s | 20s");
  expect(report).toContain("1000 / 200 / 100");
  expect(report).toContain("$0.2500 (1/3)");
  expect(report).toContain("not matched pairs");
  expect(report).toContain("Incomplete benchmark");
  expect(report).not.toContain("Lenient");
  expect(report).toContain("a".repeat(40));
});

test("all three arms render independently without pooling their attempts", () => {
  const dir = fixture();
  const arms = ["control", "treatment", "playwright"].map((name) =>
    readBenchmarkArm({ name, path: dir }),
  );
  const summaries = summarizePublicWeb(arms);
  expect(summaries.map((s) => [s.arm, s.passes, s.intended])).toEqual([
    ["control", 1, 4],
    ["treatment", 1, 4],
    ["playwright", 1, 4],
  ]);
  const report = renderMarkdown(
    "public-web",
    arms.map(summarizeArm),
    undefined,
    {},
    arms,
  );
  for (const name of ["control", "treatment", "playwright"])
    expect(report).toContain(`| ${name} |`);
  // A trial that errored before grading takes the grading of its task's other trials.
  const mixed = arms[0].trials.map((trial) =>
    trial.id === "trial-1"
      ? trial
      : {
          ...trial,
          taskName: "search",
          taskGrading: trial.error ? undefined : "shape/range rules",
        },
  );
  expect(publicWebStats(mixed)).toMatchObject({
    passesByGrading: [
      { grading: "end state", passes: 1, recorded: 1 },
      { grading: "shape/range rules", passes: 0, recorded: 2 },
    ],
    checked: { passes: 1, recorded: 1 },
    formatOnly: { passes: 0, recorded: 2 },
  });
  const twoTasks = arms.map((arm, index) => ({
    ...arm,
    trials: arm.trials.map((trial) => ({
      ...trial,
      taskName: index === 1 ? "another" : trial.taskName,
    })),
  }));
  const perTask = renderMarkdown(
    "public-web",
    twoTasks.map(summarizeArm),
    undefined,
    {},
    twoTasks,
  )
    .split("### Per task")[1]
    .split("\n")
    .flatMap((line) => line.match(/^\| (\w+) \| (\w+) \|/)?.slice(1, 3) ?? []);
  expect(perTask).toEqual([
    "Task",
    "Arm",
    "another",
    "treatment",
    "example",
    "control",
    "example",
    "playwright",
  ]);
  expect(publicWebStats([])).toMatchObject({
    recorded: 0,
    passes: 0,
    passesByGrading: [],
    recordedCostUsd: undefined,
    medianAgentMs: undefined,
  });
});

interface TrialSpec {
  task?: string;
  reward?: number;
  seconds?: number;
  pair?: string;
  first?: string;
  rewards?: Record<string, number>;
  stepError?: string;
  cost?: number;
  source?: Record<string, unknown>;
  answer?: unknown;
  calls?: { function_name: string; arguments: unknown }[];
  toolsets?: string[];
}

// A Harbor job directory per arm, one trial directory per spec.
function job(specs: TrialSpec[]) {
  const dir = mkdtempSync(join(tmpdir(), "public-web-pairs-"));
  dirs.push(dir);
  const json = (path: string, data: unknown) => {
    mkdirSync(join(path, ".."), { recursive: true });
    writeFileSync(path, JSON.stringify(data));
  };
  json(join(dir, "config.json"), { job_name: "public-web" });
  json(join(dir, "result.json"), { n_total_trials: specs.length, stats: {} });
  specs.forEach((spec, index) => {
    const trial = join(dir, `trial-${index}`);
    const rewards = {
      reward: spec.reward ?? 1,
      finalized: spec.stepError ? 0 : 1,
      ...spec.rewards,
    };
    json(join(trial, "result.json"), {
      id: `trial-${index}`,
      trial_name: `trial-${index}`,
      task_name: `public-web/${spec.task ?? "search"}`,
      source: "public-web",
      config: { agent: { name: "codex", model_name: "model" } },
      verifier_result: { rewards },
      step_results: [
        {
          exception_info: spec.stepError
            ? { exception_type: spec.stepError, exception_message: "failed" }
            : undefined,
          agent_execution: {
            started_at: "2026-01-01T00:00:00Z",
            finished_at: new Date(
              Date.UTC(2026, 0, 1) + (spec.seconds ?? 10) * 1000,
            ).toISOString(),
          },
          agent_result: { cost_usd: spec.cost },
        },
      ],
    });
    json(join(trial, "steps/run/verifier/source.json"), {
      sha: "a".repeat(40),
      grading: "pinned rules",
      domain: "example.com",
      stage: "find",
      limits: { browser_calls: 40, cost_usd: 2 },
      ...spec.source,
    });
    json(join(trial, "steps/run/verifier/grade.json"), { answer: spec.answer });
    json(join(trial, "steps/run/verifier/kernel-mcp-result.json"), {
      enabled_toolsets: spec.toolsets ?? ["playwright", "webmcp"],
    });
    if (spec.calls)
      json(join(trial, "steps/run/agent/trajectory.json"), {
        steps: [{ tool_calls: spec.calls }],
      });
    if (spec.pair)
      json(join(trial, "pair.json"), {
        id: spec.pair,
        baseline: "control",
        candidate: "treatment",
        first: spec.first ?? "control",
      });
  });
  return dir;
}

test("a model provider failure is an errored trial, not a failed task", () => {
  const arm = readBenchmarkArm({
    name: "control",
    path: job([
      {},
      { reward: 0, stepError: "AgentAuthenticationError" },
      { reward: 0, stepError: "AgentTimeoutError" },
    ]),
  });
  const byId = [...arm.trials].sort((a, b) => a.id.localeCompare(b.id));
  expect(byId.map((trial) => trial.errorType)).toEqual([
    undefined,
    "AgentAuthenticationError",
    undefined,
  ]);
  expect(publicWebStats(arm.trials).stops).toEqual([
    { reason: "errored (AgentAuthenticationError)", count: 1 },
  ]);
  const report = renderMarkdown(
    "public-web",
    [summarizeArm(arm)],
    undefined,
    { control: 0 },
    [arm],
  );
  expect(report).toContain("Incomplete benchmark");
  expect(report).toContain("had 1 infrastructure failure");
});

test("spend over the task's limit and a used-up call cap are reported, and only overspending fails a pass", () => {
  const arm = readBenchmarkArm({
    name: "control",
    path: job([
      { cost: 2.5 },
      { cost: 1.5, rewards: { call_cap_hit: 1 } },
      { reward: 0, rewards: { call_cap_hit: 1 } },
    ]),
  });
  expect(publicWebStats(arm.trials)).toMatchObject({
    passes: 1,
    stops: [
      { reason: "call cap", count: 1 },
      { reason: "over spend limit", count: 1 },
    ],
  });
});

test("spend-adjusted scores agree across the report, summary and Braintrust", () => {
  const dir = job([{ cost: 2.5 }, { cost: 2 }, {}]);
  rmSync(join(dir, "trial-0/steps/run/verifier/source.json"));
  writeFileSync(
    join(dir, "task-plan.json"),
    JSON.stringify({
      search: {
        attempts: 3,
        source: "public-web",
        metadata: { grading: "pinned rules", limits: { cost_usd: 2 } },
      },
    }),
  );
  const arm = readBenchmarkArm({ name: "control", path: dir });
  expect(publicWebStats(arm.trials).passes).toBe(2);
  expect(summarizeArm(arm).lenient).toBe(2);
  const events = buildExperimentEvents([arm], "spend-test")
    .filter((event) => event.span_attributes?.type === "eval")
    .sort((a, b) =>
      String(a.metadata?.trialName).localeCompare(
        String(b.metadata?.trialName),
      ),
    );
  expect(events.map((event) => event.output)).toMatchObject([
    { reward: 0 },
    { reward: 1 },
    { reward: 1 },
  ]);
  expect(events.map((event) => event.scores?.reward)).toEqual([0, 1, 1]);
  expect(events.map((event) => event.metadata?.verdict)).toEqual([
    "false_negative",
    "correct",
    "correct",
  ]);
  expect(events[0].metadata?.rawRewards).toMatchObject({ reward: 1 });
  expect(events[0].metadata?.scores).toMatchObject({ accuracy: 0 });
  expect(
    renderMarkdown("public-web", [summarizeArm(arm)], undefined, {}, [arm]),
  ).toContain("| 3/3 | 2/3");

  const path = join(dir, "trial-0/result.json");
  const legacy = JSON.parse(readFileSync(path, "utf8"));
  legacy.source = "clawbench";
  writeFileSync(path, JSON.stringify(legacy));
  expect(
    readBenchmarkArm({ name: "control", path: dir }).trials.find(
      (trial) => trial.id === "trial-0",
    )?.rewards.reward,
  ).toBe(1);
});

test("planned tasks retain setup failures and missing attempts in every denominator", () => {
  const dir = job([
    { task: "github-merged-pr" },
    { task: "booking-house-rules", reward: 0, stepError: "RuntimeError" },
    { task: "booking-house-rules", reward: 0, stepError: "RuntimeError" },
  ]);
  for (const index of [1, 2]) {
    rmSync(join(dir, `trial-${index}/steps/run/verifier`), { recursive: true });
    const path = join(dir, `trial-${index}/result.json`);
    const result = JSON.parse(readFileSync(path, "utf8"));
    delete result.verifier_result;
    writeFileSync(path, JSON.stringify(result));
  }
  writeFileSync(
    join(dir, "result.json"),
    JSON.stringify({ n_total_trials: 6 }),
  );
  writeFileSync(
    join(dir, "task-plan.json"),
    JSON.stringify({
      "github-merged-pr": {
        attempts: 2,
        source: "public-web",
        metadata: { grading: "pinned rules" },
      },
      "booking-house-rules": {
        attempts: 2,
        source: "public-web",
        metadata: {
          grading: "pinned rules",
          xwebmcp_sha: "a".repeat(40),
          site: "booking.com",
        },
      },
      "target-search-first-result": {
        attempts: 2,
        source: "public-web",
        metadata: { grading: "shape/range rules" },
      },
    }),
  );
  const arms = ["control", "treatment", "playwright"].map((name) =>
    readBenchmarkArm({ name, path: dir }),
  );
  for (const summary of summarizePublicWeb(arms)) {
    expect(summary).toMatchObject({
      intended: 6,
      recorded: 3,
      checked: { passes: 1, recorded: 3, intended: 4, interval: wilson(1, 4) },
      formatOnly: {
        passes: 0,
        recorded: 0,
        intended: 2,
        interval: wilson(0, 2),
      },
    });
    expect(
      summary.tasks.find((task) => task.task === "booking-house-rules"),
    ).toMatchObject({
      grading: ["pinned rules"],
      intended: 2,
      recorded: 2,
      passes: 0,
    });
    expect(
      summary.tasks.find((task) => task.task === "target-search-first-result"),
    ).toMatchObject({
      grading: ["shape/range rules"],
      intended: 2,
      recorded: 0,
      passes: 0,
    });
  }
  expect(
    arms[0].trials.find((trial) => trial.taskName === "booking-house-rules"),
  ).toMatchObject({
    taskGrading: "pinned rules",
    sourceRevision: "a".repeat(40),
    taskInfo: { domain: "booking.com" },
  });
  const report = renderMarkdown(
    "public-web",
    arms.map(summarizeArm),
    undefined,
    {},
    arms,
  );
  expect(report).toContain("| 3/6 | 1/4 (5–70%) | 0/2 |");
  expect(report).toContain(
    "target-search-first-result | control | shape/range rules | 0/2",
  );
  expect(report).toContain("Incomplete benchmark");

  for (const index of [0, 1, 2])
    rmSync(join(dir, `trial-${index}`), { recursive: true });
  rmSync(join(dir, "config.json"));
  rmSync(join(dir, "result.json"));
  const empty = readBenchmarkArm({ name: "control", path: dir });
  const [summary] = summarizePublicWeb([empty]);
  expect(summary).toMatchObject({
    intended: 6,
    recorded: 0,
    checked: { passes: 0, intended: 4, interval: wilson(0, 4) },
    formatOnly: { passes: 0, intended: 2, interval: wilson(0, 2) },
  });
  expect(summary.tasks).toHaveLength(3);
  expect(summarizeArm(empty).complete).toBe(false);
  expect(
    renderMarkdown("Benchmark", [summarizeArm(empty)], undefined, {}, [empty]),
  ).toContain("| 0/6 | 0/4");
});

test("legacy incomplete jobs do not report partial denominators or unknown grading as format-only", () => {
  const arm = readBenchmarkArm({ name: "control", path: fixture() });
  const [summary] = summarizePublicWeb([arm]);
  expect(summary.checked).toMatchObject({
    intended: null,
    interval: undefined,
  });
  expect(summary.tasks[0]).toMatchObject({
    intended: null,
    interval: undefined,
  });
  const unknown = publicWebStats(
    arm.trials.map((trial) => ({ ...trial, taskGrading: undefined })),
  );
  expect(unknown.formatOnly.recorded).toBe(0);
  expect(unknown.checked.interval).toBeUndefined();
});

test("tool use separates injected from native tools and tries from successes", () => {
  const arm = readBenchmarkArm({
    name: "treatment",
    path: job([
      { rewards: { injected_tool_invoked: 1, injected_tool_completed: 1 } },
      { rewards: { injected_tool_invoked: 1, native_tool_invoked: 1 } },
      { rewards: { webmcp_invoked_from_code: 1 } },
    ]),
  });
  expect(publicWebStats(arm.trials)).toMatchObject({
    injectedTool: { completed: 1, attempted: 2 },
    nativeTool: { completed: 0, attempted: 1 },
    invokedFromCode: 1,
  });
});

test("trials that reach the site outside the browser tools are flagged for review", () => {
  const browser = (code: string) => ({
    function_name: "mcp__kernel__execute_playwright_code",
    arguments: { session_id: "s", code },
  });
  const shell = (command: string) => ({
    function_name: "shell",
    arguments: { command },
  });
  const arm = readBenchmarkArm({
    name: "playwright",
    path: job([
      {
        calls: [
          shell("cat /run/kernel-mcp/session-id"),
          browser("await page.goto('https://example.com'); return 1"),
        ],
      },
      { calls: [shell("curl -s https://api.example.com/items")] },
      { calls: [shell("cat /opt/bench/start.json; echo $KERNEL_API_KEY")] },
      {
        toolsets: ["playwright"],
        calls: [browser("return await (await fetch('/api')).json()")],
      },
      // Codex runs its tools from a script: browser tools there are browser calls, a shell is not.
      {
        calls: [
          {
            function_name: "exec",
            arguments: {
              input:
                'const r=await tools.mcp__kernel__execute_playwright_code({session_id:"s",code:"await page.goto(\'https://example.com/a\')"});\ntext(r);',
            },
          },
          {
            function_name: "exec",
            arguments: {
              input:
                'text(await tools.exec_command({cmd:"cat /run/kernel-mcp/session-id"}));',
            },
          },
        ],
      },
      {
        calls: [
          {
            function_name: "exec",
            arguments: {
              input:
                'text(await tools.exec_command({cmd:"curl https://example.com/a"}));',
            },
          },
        ],
      },
      // Unlabelled MCP calls are still browser calls, and other arms may fetch from the page.
      {
        calls: [
          {
            function_name: "mcp_tool_call",
            arguments: {
              session_id: "s",
              code: "await fetch('https://example.com')",
            },
          },
        ],
      },
    ]),
  });
  const byId = [...arm.trials].sort((a, b) => a.id.localeCompare(b.id));
  expect(byId.map(reviewFlags)).toEqual([
    [],
    [
      "HTTP client outside the browser tools",
      "task site named outside the browser tools",
    ],
    [
      "Kernel API or key outside the browser tools",
      "task or verifier files read",
    ],
    ["HTTP request from page code"],
    [],
    [
      "HTTP client outside the browser tools",
      "task site named outside the browser tools",
    ],
    [],
  ]);
  const report = renderMarkdown(
    "public-web",
    [summarizeArm(arm)],
    undefined,
    {},
    [arm],
  );
  expect(report).toContain("- playwright trial-1: HTTP client outside");
  expect(publicWebStats(arm.trials).flagged).toHaveLength(4);
});

test("matched pairs compare speed over both-pass pairs and passes over discordant ones", () => {
  const price = { agreement: { path: "price", better: "lower", tolerance: 1 } };
  const gap = { stage: "gap", grading: "shape/range rules" };
  const control = readBenchmarkArm({
    name: "control",
    path: job([
      { pair: "search#1", seconds: 40, source: price, answer: { price: 100 } },
      { pair: "search#2", seconds: 30, source: price, answer: { price: 100 } },
      { pair: "search#3", seconds: 50, reward: 0, source: price },
      { pair: "search#4", seconds: 20, source: price },
      { pair: "search#5", seconds: 20, source: price },
      { pair: "release#1", task: "release", seconds: 20, source: gap },
    ]),
  });
  const treatment = readBenchmarkArm({
    name: "treatment",
    path: job([
      {
        pair: "search#1",
        first: "treatment",
        seconds: 10,
        source: price,
        answer: { price: 120 },
        rewards: { injected_tool_completed: 1 },
      },
      {
        pair: "search#2",
        seconds: 20,
        source: price,
        answer: { price: 100.5 },
      },
      { pair: "search#3", seconds: 10, source: price },
      {
        pair: "search#4",
        reward: 0,
        stepError: "ApiRateLimitError",
        source: price,
      },
      // No control trial has this pair, so it is not counted.
      { pair: "search#9", seconds: 5, source: price },
      { pair: "release#1", task: "release", seconds: 25, source: gap },
    ]),
  });
  const [pairs] = summarizePairs([control, treatment]);
  expect(pairs).toMatchObject({ baseline: "control", candidate: "treatment" });
  expect(pairs.tasks.map((task) => [task.task, task.placebo])).toEqual([
    ["release", true],
    ["search", false],
  ]);
  // search#4 errored in treatment and search#5 has no partner, so three pairs are complete.
  expect(pairs.tasks[1]).toMatchObject({
    pairs: 3,
    both: 2,
    onlyBaseline: 0,
    onlyCandidate: 1,
    passP: 1,
    baselineMedianMs: 35000,
    candidateMedianMs: 15000,
    speedup: 2.75,
    faster: 2,
    slower: 0,
    speedP: 0.5,
    agreement: { checked: 2, candidateWorse: 1, baselineWorse: 0 },
    injectedCompleted: 1,
    candidateFirst: 1,
  });
  // The pooled row leaves the placebo out.
  expect(pairs.covered).toMatchObject({ pairs: 3, both: 2 });
  expect(pairs.tasks[0]).toMatchObject({ pairs: 1, faster: 0, slower: 1 });

  const report = renderMarkdown(
    "public-web",
    [control, treatment].map(summarizeArm),
    undefined,
    {},
    [control, treatment],
  );
  expect(report).toContain("### Matched pairs: control vs treatment");
  expect(report).toContain(
    "| search | 3 | 2 | 0 / 1 (p=1.00) | 35s → 15s | 2.75× | 2 / 0 (p=0.50) | control worse 0 · treatment worse 1 of 2 | 1/3 |",
  );
  expect(report).toContain("| release (placebo) | 1 | 1 |");
  expect(report).toContain("| All tool-covered tasks | 3 | 2 |");
  expect(report).not.toContain("not matched pairs");

  const same = { agreement: { path: "games[].game", same: true } };
  const games = (...names: string[]) => ({
    games: names.map((game) => ({ game })),
  });
  const [compared] = summarizePairs([
    readBenchmarkArm({
      name: "control",
      path: job([
        { pair: "a#1", source: same, answer: games("Civ V", "Civ VI™") },
        { pair: "a#2", source: same, answer: games("Civ V") },
      ]),
    }),
    readBenchmarkArm({
      name: "treatment",
      path: job([
        { pair: "a#1", source: same, answer: games("civ  vi", "CIV V") },
        { pair: "a#2", source: same, answer: games("Civ VII") },
      ]),
    }),
  ]);
  expect(compared.tasks[0].agreement).toEqual({ checked: 2, differed: 1 });
});

test("interval and sign-test statistics", () => {
  const [low, high] = wilson(5, 5) as [number, number];
  expect([low.toFixed(3), high.toFixed(3)]).toEqual(["0.566", "1.000"]);
  expect(wilson(0, 0)).toBeUndefined();
  expect(signTest(5, 5)).toBeCloseTo(0.0625);
  expect(signTest(4, 5)).toBeCloseTo(0.375);
  expect(signTest(0, 0)).toBeUndefined();
});

test("split metadata propagates to trials, Braintrust rows and per-split summary tables", () => {
  const multiDir = job([
    {
      task: "train-task",
      reward: 1,
      seconds: 20,
      source: { split: "train", grading: "pinned rules" },
    },
    {
      task: "val-task",
      reward: 0,
      seconds: 40,
      source: { split: "val", grading: "end state" },
    },
    {
      task: "test-task",
      reward: 1,
      seconds: 30,
      source: { split: "test", grading: "shape/range rules" },
    },
  ]);
  writeFileSync(
    join(multiDir, "result.json"),
    JSON.stringify({ n_total_trials: 4, stats: {} }),
  );
  writeFileSync(
    join(multiDir, "task-plan.json"),
    JSON.stringify({
      "train-task": {
        attempts: 1,
        source: "public-web",
        metadata: { grading: "pinned rules", split: "train" },
      },
      "val-task": {
        attempts: 2,
        source: "public-web",
        metadata: { grading: "end state", split: "val" },
      },
      "test-task": {
        attempts: 1,
        source: "public-web",
        metadata: { grading: "shape/range rules", split: "test" },
      },
    }),
  );
  // Missing source.json on an errored trial still inherits split from task-plan.json.
  rmSync(join(multiDir, "trial-1/steps/run/verifier/source.json"));
  const multiArm = readBenchmarkArm({ name: "treatment", path: multiDir });
  expect(multiArm.trials.map((trial) => [trial.taskName, trial.split])).toEqual(
    [
      ["test-task", "test"],
      ["train-task", "train"],
      ["val-task", "val"],
    ],
  );

  const [summary] = summarizePublicWeb([multiArm]);
  expect(summary.splits.map((entry) => entry.split)).toEqual([
    "train",
    "val",
    "test",
  ]);
  expect(summary.splits).toMatchObject([
    {
      split: "train",
      recorded: 1,
      intended: 1,
      checked: { passes: 1, intended: 1 },
      formatOnly: { passes: 0, intended: 0 },
    },
    {
      split: "val",
      recorded: 1,
      intended: 2,
      checked: { passes: 0, intended: 2 },
      formatOnly: { passes: 0, intended: 0 },
    },
    {
      split: "test",
      recorded: 1,
      intended: 1,
      checked: { passes: 0, intended: 0 },
      formatOnly: { passes: 1, intended: 1 },
    },
  ]);

  const multiReport = renderMarkdown(
    "public-web",
    [summarizeArm(multiArm)],
    undefined,
    {},
    [multiArm],
  );
  expect(multiReport).toContain("### Per split");
  expect(multiReport).toContain("| train | treatment | 1/1 | 1/1");
  expect(multiReport).toContain("| val | treatment | 1/2 | 0/2");
  expect(multiReport).toContain(
    "| test | treatment | 1/1 | — | 1/1 | 30s | 30s |",
  );
  expect(multiReport).toContain("| Task | Arm | Split | Grading |");
  expect(multiReport).toContain("Splits: train, val, test.");

  const evalEvents = buildExperimentEvents([multiArm], "split-exp").filter(
    (event) => event.span_attributes.type === "eval",
  );
  expect(
    evalEvents.map((event) => [
      (event.input as { taskName: string }).taskName,
      event.metadata?.split,
    ]),
  ).toEqual([
    ["test-task", "test"],
    ["train-task", "train"],
    ["val-task", "val"],
  ]);

  // A single-split run omits the redundant per-split table but still records its split.
  const singleDir = job([
    {
      task: "train-task",
      reward: 1,
      seconds: 15,
      source: { split: "train", grading: "pinned rules" },
    },
  ]);
  const singleArm = readBenchmarkArm({ name: "treatment", path: singleDir });
  const singleReport = renderMarkdown(
    "public-web",
    [summarizeArm(singleArm)],
    undefined,
    {},
    [singleArm],
  );
  expect(singleReport).not.toContain("### Per split");
  expect(singleReport).toContain("| Task | Arm | Split | Grading |");
  expect(singleReport).toContain("Split: train.");
});
