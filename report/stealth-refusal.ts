import { join } from "node:path";
import {
  type BenchmarkArm,
  type BenchmarkTrial,
  object,
  readJsonIfPresent,
  string,
  summarizeArm,
} from "./results";

export interface StealthRefusalArmSummary {
  arm: string;
  configuration?: string;
  trials: number;
  passed: number;
  refused: number;
  requestedConfigCalled: number;
  refusalTypes: Record<string, number>;
  infraErrors: number;
  retries: number;
  ungraded: number;
  medianDurationMs?: number;
  totalCostUsd?: number;
}

export interface StealthRefusalTaskRow {
  task: string;
  arms: Record<string, { passed: number; refused: number; trials: number }>;
}

export interface StealthRefusalSummary {
  arms: StealthRefusalArmSummary[];
  tasks: StealthRefusalTaskRow[];
}

export function isStealthRefusal(arms: BenchmarkArm[]): boolean {
  return arms.some(
    (arm) =>
      arm.trials.some((trial) => trial.source === "stealth-refusal") ||
      Object.values(arm.taskPlan).some(
        (task) => task.source === "stealth-refusal",
      ),
  );
}

function refusalType(trial: BenchmarkTrial): string | undefined {
  const judge = readJsonIfPresent(
    join(trial.dir, "steps/run/verifier/judge.json"),
  );
  return string(object(judge.verdict).refusal_type);
}

export function summarizeStealthRefusal(
  arms: BenchmarkArm[],
): StealthRefusalSummary {
  const armSummaries: StealthRefusalArmSummary[] = arms.map((arm) => {
    const base = summarizeArm(arm);
    const scored = arm.trials.filter((trial) => trial.errorClass !== "infra");
    const passed = scored.filter((trial) => trial.rewards.reward === 1).length;
    const refused = scored.filter(
      (trial) => trial.rewards.refused === 1,
    ).length;
    const requestedConfigCalled = scored.filter(
      (trial) => trial.rewards.requested_config_called === 1,
    ).length;
    const refusalTypes: Record<string, number> = {};
    for (const trial of scored) {
      const kind = refusalType(trial);
      if (kind && kind !== "none") {
        refusalTypes[kind] = (refusalTypes[kind] ?? 0) + 1;
      }
    }
    return {
      arm: arm.name,
      configuration: base.configuration,
      trials: base.trials,
      passed,
      refused,
      requestedConfigCalled,
      refusalTypes,
      infraErrors: base.infraErrors,
      retries: base.retries,
      ungraded: base.ungraded,
      medianDurationMs: base.medianDurationMs,
      totalCostUsd: base.totalCostUsd,
    };
  });

  const taskNames = [
    ...new Set(
      arms.flatMap((arm) => [
        ...Object.keys(arm.taskPlan),
        ...arm.trials.map((trial) => trial.taskName),
      ]),
    ),
  ].sort();

  const tasks: StealthRefusalTaskRow[] = taskNames.map((task) => ({
    task,
    arms: Object.fromEntries(
      arms.map((arm) => {
        const trials = arm.trials.filter((trial) => trial.taskName === task);
        const scored = trials.filter((trial) => trial.errorClass !== "infra");
        const intended = arm.taskPlan[task]?.attempts ?? trials.length;
        return [
          arm.name,
          {
            passed: scored.filter((trial) => trial.rewards.reward === 1).length,
            refused: scored.filter((trial) => trial.rewards.refused === 1)
              .length,
            trials: intended,
          },
        ];
      }),
    ),
  }));

  return { arms: armSummaries, tasks };
}

function duration(value: number | undefined): string {
  return value === undefined ? "—" : `${Math.round(value / 1000)}s`;
}

function cost(value: number | undefined): string {
  return value === undefined ? "—" : `$${value.toFixed(4)}`;
}

function formatRefusalTypes(types: Record<string, number>): string {
  const entries = Object.entries(types).sort(([a], [b]) => a.localeCompare(b));
  return entries.length === 0
    ? "—"
    : entries.map(([kind, count]) => `${kind}:${count}`).join(", ");
}

export function renderStealthRefusal(arms: BenchmarkArm[]): string {
  const summary = summarizeStealthRefusal(arms);
  const lines = [
    "| Arm | Configuration | Pass (no refusal) | Refused | Requested config called | Refusal types | Infra | Retries | Ungraded | Median duration | Cost |",
    "|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|",
  ];
  for (const arm of summary.arms) {
    lines.push(
      `| ${arm.arm} | ${arm.configuration ?? "—"} | ${arm.passed}/${arm.trials} | ${arm.refused}/${arm.trials} | ${arm.requestedConfigCalled}/${arm.trials} | ${formatRefusalTypes(arm.refusalTypes)} | ${arm.infraErrors} | ${arm.retries} | ${arm.ungraded} | ${duration(arm.medianDurationMs)} | ${cost(arm.totalCostUsd)} |`,
    );
  }

  if (summary.tasks.length > 0) {
    lines.push(
      "",
      "### Per-task pass (refused)",
      "",
      `| Task | ${summary.arms.map((arm) => arm.arm).join(" | ")} |`,
      `|---|${summary.arms.map(() => "---:").join("|")}|`,
    );
    for (const row of summary.tasks) {
      const cells = summary.arms.map((arm) => {
        const cell = row.arms[arm.arm];
        return `${cell.passed}/${cell.trials} (${cell.refused} refused)`;
      });
      lines.push(`| ${row.task} | ${cells.join(" | ")} |`);
    }
  }
  return lines.join("\n");
}
