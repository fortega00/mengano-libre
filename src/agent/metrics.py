from .db import Store
from .policy import TOOL_NAMES

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
USAGE_FIELDS = ("calls", "calls_without_cost", "cost_usd", "prompt_tokens", "cached_tokens", "completion_tokens")


def render_metrics(store: Store) -> str:
    lines = []

    def metric(name, kind, samples):
        full = f"mengano_{name}"
        lines.append(f"# TYPE {full} {kind}")
        lines.extend(f"{full}{suffix} {value}" for suffix, value in samples)

    with store.transaction(write=False) as conn:
        metric("sessions_total", "counter", [("", conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0])])
        validation = conn.execute(
            """SELECT COUNT(*) AS total, COUNT(error) AS errors
               FROM traces WHERE kind = 'validation'"""
        ).fetchone()
        metric("agent_responses_total", "counter", [
            ('{outcome="valid"}', validation["total"] - validation["errors"]),
            ('{outcome="validation_error"}', validation["errors"]),
        ])
        tool_counts, tool_errors, histogram = [], [], []
        for tool in TOOL_NAMES:
            label = f'tool="{tool}"'
            buckets = ", ".join("COUNT(CASE WHEN latency_ms <= ? THEN 1 END)" for _ in BUCKETS)
            count, errors, total, *counts = conn.execute(
                f"""SELECT COUNT(*), COUNT(error), COALESCE(SUM(latency_ms), 0), {buckets}
                    FROM traces WHERE kind = 'tool' AND tool = ?""",
                (*(value * 1000 for value in BUCKETS), tool),
            ).fetchone()
            tool_counts.append((f"{{{label}}}", count))
            tool_errors.append((f"{{{label}}}", errors))
            histogram.extend((f'_bucket{{{label},le="{value}"}}', seen) for value, seen in zip(BUCKETS, counts))
            histogram.extend([
                (f'_bucket{{{label},le="+Inf"}}', count),
                (f"_sum{{{label}}}", total / 1000),
                (f"_count{{{label}}}", count),
            ])
        metric("tool_calls_total", "counter", tool_counts)
        metric("tool_errors_total", "counter", tool_errors)
        metric("tool_duration_seconds", "histogram", histogram)
        statuses = dict(conn.execute(
            """SELECT status_code, COUNT(*) FROM traces
               WHERE kind = 'model' AND (status_code = 429 OR status_code BETWEEN 500 AND 599)
               GROUP BY status_code"""
        ).fetchall())
        statuses.setdefault(429, 0)
        statuses.setdefault(500, 0)
        metric("deepseek_http_errors_total", "counter", [
            (f'{{status="{status}"}}', count) for status, count in sorted(statuses.items())
        ])
        usage = {"chat": conn.execute(
            """SELECT COUNT(*), COUNT(*) - COUNT(cost_usd), COALESCE(SUM(cost_usd), 0),
               COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(cached_tokens), 0),
               COALESCE(SUM(completion_tokens), 0) FROM traces WHERE kind = 'model'"""
        ).fetchone()}
        for part in ("agent", "judge"):
            fields = ", ".join(f"COALESCE(SUM(json_extract(report, '$.{part}_usage.{field}')), 0)"
                               for field in USAGE_FIELDS)
            usage[f"eval_{part}"] = conn.execute(f"SELECT {fields} FROM eval_attempts").fetchone()
        for index, metric_name in enumerate((
            "llm_calls_total", "llm_calls_without_cost_total", "llm_cost_usd_total",
            "llm_input_tokens_total", "llm_cached_input_tokens_total", "llm_output_tokens_total",
        )):
            metric(metric_name, "counter", [(f'{{source="{source}"}}', values[index]) for source, values in usage.items()])

        job_counts = dict(conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"))
        metric("queue_jobs", "gauge", [(f'{{status="{status}"}}', job_counts.get(status, 0))
                                       for status in ("PENDING", "RUNNING")])
        metric("completed_jobs_total", "counter", [(f'{{status="{status}"}}', job_counts.get(status, 0))
                                                  for status in ("DONE", "NEEDS_HUMAN")])
        outbox_counts = dict(conn.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status"))
        metric("outbox_deliveries", "gauge", [(f'{{status="{status}"}}', outbox_counts.get(status, 0))
                                            for status in ("PENDING", "SENDING")])
        metric("langfuse_exports_total", "counter", [
            ('{result="failed"}', conn.execute("SELECT COUNT(*) FROM traces WHERE kind='export' AND error IS NOT NULL").fetchone()[0]),
            ('{result="sent"}', conn.execute("SELECT COUNT(*) FROM traces WHERE kind='export' AND error IS NULL").fetchone()[0]),
        ])

        buckets = ", ".join("COUNT(CASE WHEN seconds <= ? THEN 1 END)" for _ in BUCKETS)
        total, seconds, *counts = conn.execute(
            f"""WITH durations AS (
                    SELECT MAX(0, (julianday(finished_at) - julianday(started_at)) * 86400) AS seconds
                    FROM runs WHERE finished_at IS NOT NULL)
                SELECT COUNT(*), COALESCE(SUM(seconds), 0), {buckets} FROM durations""", BUCKETS,
        ).fetchone()
        metric("run_duration_seconds", "histogram",
               [(f'_bucket{{le="{bound}"}}', seen) for bound, seen in zip(BUCKETS, counts)]
               + [('_bucket{le="+Inf"}', total), ("_sum", seconds), ("_count", total)])

        suite = conn.execute("SELECT id, expected_cases FROM eval_suites ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
        if suite is None:
            total, passed, policy, clarity, tone = conn.execute(
                """SELECT COUNT(*), COALESCE(SUM(passed), 0),
                   AVG(policy_score), AVG(clarity_score), AVG(tone_score) FROM eval_results"""
            ).fetchone()
            results = {"passed": passed, "failed": total - passed, "error": 0, "pending": 0}
        else:
            results = dict(conn.execute("SELECT status, COUNT(*) FROM eval_attempts WHERE suite_id = ? GROUP BY status",
                                        (suite["id"],)))
            results["pending"] = max(0, suite["expected_cases"] - sum(results.values()))
            policy, clarity, tone = conn.execute(
                """SELECT AVG(json_extract(report, '$.judgment.policy_score')),
                   AVG(json_extract(report, '$.judgment.clarity_score')),
                   AVG(json_extract(report, '$.judgment.tone_score')) FROM eval_attempts WHERE suite_id = ?""",
                (suite["id"],),
            ).fetchone()
        metric("eval_cases", "gauge", [(f'{{result="{status}"}}', results.get(status, 0))
                                       for status in ("passed", "failed", "error", "pending")])
        metric("eval_score", "gauge", [
            (f'{{dimension="{label}"}}', value) for label, value in
            (("policy", policy), ("clarity", clarity), ("tone", tone)) if value is not None
        ])
    metric("worker_ready", "gauge", [("", int(store.worker_ready()))])
    return "\n".join(lines) + "\n"
