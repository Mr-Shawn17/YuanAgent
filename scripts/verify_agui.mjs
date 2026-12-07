#!/usr/bin/env node
// AG-UI 1.0 流级校验（票 14）：对录制的 SSE 事件流跑官方 verifyEvents + 结构不变量。
// 用法：node scripts/verify_agui.mjs <recordings 目录>（默认 build/agui-recordings）
// 依赖：frontend/node_modules 的 @ag-ui/client（PR1 以 devDependency 引入，PR4 转正式）。
// 退出码：0 = 全部流零警告且不变量成立；1 = 有流失败/警告；2 = 用法或环境错误。
//
// 每个录制文件是一份 jsonl：每行一个 AG-UI 事件（pytest 集成测试录制，S5.x）。
// 校验两层：
//   1. 官方 verifyEvents（@ag-ui/client）：事件序列语义；兼容性告警走 console.warn，
//      本脚本一律视为失败（S6.2 的「零警告」口径）；
//   2. 结构不变量（与 pytest 层 S5.21 同口径）：首事件 RUN_STARTED、恰一个终态、
//      无 STATE_SNAPSHOT、每个 RUN_FINISHED 之前必有 MESSAGES_SNAPSHOT。

import { createRequire } from "node:module";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND = path.resolve(HERE, "..", "frontend");
const ROOT = path.resolve(process.argv[2] ?? "build/agui-recordings");

if (!existsSync(path.join(FRONTEND, "node_modules", "@ag-ui", "client"))) {
  console.error(`缺少 @ag-ui/client：请先在 frontend/ 执行 npm install（确认项 5）`);
  process.exit(2);
}
const require = createRequire(path.join(FRONTEND, "package.json"));
const { verifyEvents } = require("@ag-ui/client");
const { from, toArray, lastValueFrom } = require("rxjs");

if (!existsSync(ROOT)) {
  console.error(`录制目录不存在：${ROOT}`);
  process.exit(2);
}

// 客户端的兼容性告警走 console.warn：收起来而不是刷屏，并一律视为失败
let warnings = [];
const originalWarn = console.warn;
console.warn = (...args) => {
  warnings.push(args.map(String).join(" "));
};

function jsonlFiles(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (name.endsWith(".jsonl")) out.push(full);
  }
  return out.sort();
}

function structuralProblems(events) {
  const problems = [];
  if (events.length === 0) return ["空流"];
  if (events[0].type !== "RUN_STARTED") {
    problems.push(`首事件不是 RUN_STARTED（是 ${events[0].type}）`);
  }
  const terminals = events.filter(
    (event) => event.type === "RUN_FINISHED" || event.type === "RUN_ERROR"
  ).length;
  if (terminals !== 1) problems.push(`终态事件数量 = ${terminals}`);
  if (events.some((event) => event.type === "STATE_SNAPSHOT")) {
    problems.push("出现了 STATE_SNAPSHOT（契约规定永不发）");
  }
  events.forEach((event, index) => {
    if (
      event.type === "RUN_FINISHED" &&
      !events.slice(0, index).some((item) => item.type === "MESSAGES_SNAPSHOT")
    ) {
      problems.push(`RUN_FINISHED（第 ${index} 个事件）之前没有 MESSAGES_SNAPSHOT`);
    }
  });
  return problems;
}

async function verifyFile(file) {
  let events;
  try {
    events = readFileSync(file, "utf8")
      .split("\n")
      .filter((line) => line.trim())
      .map((line) => JSON.parse(line));
  } catch (error) {
    return [`jsonl 解析失败: ${error?.message ?? error}`];
  }
  const problems = structuralProblems(events);
  warnings = [];
  try {
    await lastValueFrom(from(structuredClone(events)).pipe(verifyEvents(), toArray()));
  } catch (error) {
    problems.push(`verifyEvents 抛错: ${error?.message ?? error}`);
  }
  problems.push(...warnings.map((w) => `警告: ${w}`));
  return problems;
}

const files = jsonlFiles(ROOT);
if (files.length === 0) {
  console.error(`目录里没有 .jsonl 录制流：${ROOT}`);
  process.exit(2);
}

let failed = 0;
for (const file of files) {
  const problems = await verifyFile(file);
  const rel = path.relative(ROOT, file);
  if (problems.length === 0) {
    console.log(`PASS  ${rel}`);
  } else {
    failed += 1;
    console.log(`FAIL  ${rel}`);
    for (const problem of problems) console.log(`      - ${problem}`);
  }
}

console.warn = originalWarn;
console.log(`\n${files.length - failed}/${files.length} 条流通过校验`);
process.exit(failed === 0 ? 0 : 1);
