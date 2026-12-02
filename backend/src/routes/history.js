
const express = require("express");

const { getHistory } = require("../services/dynamodb");
const { parseTime } = require("../utils/time");
const requireApiKey = require("../middleware/apiKey");

const router = express.Router();

router.use(requireApiKey);

// Time constants
const SECOND_MS = 1000;
const MINUTE_MS = 60 * SECOND_MS;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;

const THAILAND_OFFSET_MS = 7 * HOUR_MS;

// Must match the Pi's posture_status publishing interval.
const EXPECTED_POSTURE_INTERVAL_MS = 5000;

// Validate requested history range
function getRange(query) {
  if (!query.from || !query.to) {
    throw new Error("Both 'from' and 'to' are required");
  }

  const fromMs = parseTime(query.from);
  const toMs = parseTime(query.to);

  if (!Number.isFinite(fromMs) || !Number.isFinite(toMs)) {
    throw new Error("Invalid time range");
  }

  if (fromMs > toMs) {
    throw new Error("'from' must be before 'to'");
  }

  if (toMs - fromMs > 31 * DAY_MS) {
    throw new Error("Maximum history range is 31 days");
  }

  return { fromMs, toMs };
}

// Calculate bucket start using Thailand time (UTC+7)
function getBucketStart(ts, bucket) {
  const bucketSize = bucket === "day"
    ? DAY_MS
    : HOUR_MS;

  return (
    Math.floor((ts + THAILAND_OFFSET_MS) / bucketSize)
    * bucketSize
    - THAILAND_OFFSET_MS
  );
}

// POSTURE HISTORY
router.get("/posture", async (req, res, next) => {
  try {
    const { fromMs, toMs } = getRange(req.query);

    // Include the previous 5 seconds so we can determine
    // whether a posture status was already active at "from".
    const queryFrom = Math.max(
      0,
      fromMs - EXPECTED_POSTURE_INTERVAL_MS
    );

    const items = await getHistory(
      "pi#posture",
      queryFrom,
      toMs
    );

    // Keep only valid posture status records.
    const statuses = items
      .filter(item =>
        item.type === "posture_status" &&
        Number.isFinite(item.ts)
      )
      .sort((a, b) => a.ts - b.ts);

    // Count alerts only within the requested range.
    const alerts = items.filter(item =>
      Number.isFinite(item.ts) &&
      item.ts >= fromMs &&
      item.ts <= toMs &&
      item.type === "posture_state" &&
      item.state === "bad"
    ).length;

    // Accumulate milliseconds first to avoid rounding
    // every individual interval.
    const durationMs = {
      good: 0,
      bad: 0,
      away: 0
    };

    const issueDurationMs = {};

    for (let i = 0; i < statuses.length; i++) {
      const current = statuses[i];
      const next = statuses[i + 1];

      // A status is valid until the next status arrives,
      // but never longer than the expected reporting interval.
      const intervalEnd = Math.min(
        next ? next.ts : Infinity,
        current.ts + EXPECTED_POSTURE_INTERVAL_MS,
        toMs
      );

      const intervalStart = Math.max(
        current.ts,
        fromMs
      );

      const duration = Math.max(
        0,
        intervalEnd - intervalStart
      );

      if (duration === 0) continue;

      if (Object.prototype.hasOwnProperty.call(
        durationMs,
        current.state
      )) {
        durationMs[current.state] += duration;
      }

      // Pi sends issues as an array, e.g.
      // ["slouch", "head_down"]
      if (Array.isArray(current.issues)) {
        // Avoid counting a duplicated issue twice
        // within the same status interval.
        const issues = new Set(
          current.issues.filter(
            issue => typeof issue === "string"
          )
        );

        for (const issue of issues) {
          issueDurationMs[issue] =
            (issueDurationMs[issue] || 0) + duration;
        }
      }
    }

    // Convert accumulated milliseconds to seconds.
    const issues_s = Object.fromEntries(
      Object.entries(issueDurationMs).map(
        ([issue, duration]) => [
          issue,
          Math.floor(duration / SECOND_MS)
        ]
      )
    );

    // Convert raw records into the format expected by
    // the Frontend's bucketPosture().
    // Use DynamoDB ts as the common history timeline.
    const changes = statuses.map(item => ({
      type: item.type,
      state: item.state,
      unix_ms: item.ts,
      ...(Array.isArray(item.issues)
        ? { issues: item.issues }
        : {})
    }));

    res.json({
      good_s: Math.floor(durationMs.good / SECOND_MS),
      bad_s: Math.floor(durationMs.bad / SECOND_MS),
      away_s: Math.floor(durationMs.away / SECOND_MS),
      alerts,
      issues_s,
      changes
    });

  } catch (error) {
    next(error);
  }
});

// ENVIRONMENT HISTORY
router.get("/env", async (req, res, next) => {
  try {
    const { fromMs, toMs } = getRange(req.query);

    const metric = req.query.metric;
    const bucket = req.query.bucket || "hour";

    const allowedMetrics = [
      "temperature_c",
      "humidity_pct",
      "light_lux",
      "dust_pm25"
    ];

    if (!allowedMetrics.includes(metric)) {
      return res.status(400).json({
        error: "Unsupported metric"
      });
    }

    if (!["hour", "day"].includes(bucket)) {
      return res.status(400).json({
        error: "Bucket must be hour or day"
      });
    }

    const items = await getHistory(
      "esp#env",
      fromMs,
      toMs
    );

    const values = items.filter(item =>
      Number.isFinite(item.ts) &&
      Number.isFinite(item[metric])
    );

    // Store aggregate values instead of every raw reading.
    const buckets = new Map();

    for (const item of values) {
      const start = getBucketStart(item.ts, bucket);

      if (!buckets.has(start)) {
        buckets.set(start, {
          sum: 0,
          min: Infinity,
          max: -Infinity,
          count: 0
        });
      }

      const aggregate = buckets.get(start);
      const value = item[metric];

      aggregate.sum += value;
      aggregate.min = Math.min(aggregate.min, value);
      aggregate.max = Math.max(aggregate.max, value);
      aggregate.count += 1;
    }

    const points = [...buckets.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([start, aggregate]) => ({
        // ISO timestamp: safely parseable by JavaScript Date.
        t: new Date(start).toISOString(),

        avg: Number(
          (aggregate.sum / aggregate.count).toFixed(2)
        ),

        min: aggregate.min,
        max: aggregate.max,
        count: aggregate.count
      }));

    res.json({
      metric,
      points
    });

  } catch (error) {
    next(error);
  }
});

module.exports = router;
