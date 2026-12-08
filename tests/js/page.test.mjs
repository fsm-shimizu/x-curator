// 画面の純粋な関数の試験（PLAN Task 9）。page.js を DOM の無い文脈で読み、globalThis.XCPure を使う。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const src = readFileSync(new URL("../../src/x_curator/static/page.js", import.meta.url), "utf8");
const ctx = { globalThis: {} };
ctx.globalThis = ctx;
vm.runInNewContext(src, ctx);
const P = ctx.XCPure;
const plain = (x) => JSON.parse(JSON.stringify(x)); // vm の別の文脈で作った配列を同じ文脈の値にそろえる

test("文字数はコードポイントで数える（サーバーと同じ）", () => {
  assert.equal(P.count("あ😀"), 2);
  assert.equal(P.count("😀".repeat(700)), 700);
});

test("数字の下線はコードポイントの位置で引く（絵文字の後ろでもずれない）", () => {
  const text = "😀率は 36% と 1,200";
  const segs = P.segments(text, [{ start: 4, end: 6, cls: "red", tip: "本文に無い数字" }, { start: 10, end: 15, cls: "der", tip: "換算した数字" }]);
  assert.deepEqual(plain(segs.filter((s) => s.cls).map((s) => [s.text, s.cls])), [["36", "red"], ["1,200", "der"]]);
  assert.equal(segs.map((s) => s.text).join(""), text);
});

test("日時の表示は端末の時間帯に依らない", () => {
  assert.equal(P.fmtSlot("2026-12-09T12:00"), "12月9日(水) 12:00");
});

test("送る前の確かめ（サーバーの「今」で判定）", () => {
  const now = "2026-12-08T09:00";
  assert.equal(P.preCheck("", now, [], 10), "日時を選択してください");
  assert.equal(P.preCheck("2026-12-08T09:00", now, [], 10), "今より後の日時を選択してください");
  assert.equal(P.preCheck("2026-12-09T12:00", now, ["2026-12-09T12:00"], 10), "この日時にはほかの予約があります");
  assert.equal(P.preCheck("2026-12-09T12:00", now, [], 701), "700字を超えています");
  assert.equal(P.preCheck("2026-12-09T12:00", now, [], 700), null);
});

test("知らせの帯の文", () => {
  const base = { today_ok: true, last_status: "ok", last_started: "2026-12-08T06:00", candidates: 3, drafts: 3 };
  assert.deepEqual(plain(P.banners(base, "2026-12-08")), []);
  assert.deepEqual(plain(P.banners({ ...base, today_ok: false, last_status: "failed", last_started: "2026-12-08T06:04" }, "2026-12-08")), ["6:04の実行に失敗しました"]);
  assert.deepEqual(plain(P.banners({ ...base, today_ok: false, last_status: "ok", last_started: "2026-12-07T06:00" }, "2026-12-08")), []); // 実行がまだ無い日は帯を出さない（2026-12-04 清水さん）
  assert.deepEqual(plain(P.banners({ ...base, drafts: 0 }, "2026-12-08")), ["下書きを生成できませんでした"]);
});

test("リンクは http と https のときだけ", () => {
  assert.equal(P.safeHref("https://e.com/a"), "https://e.com/a");
  assert.equal(P.safeHref("javascript:alert(1)"), null);
  assert.equal(P.safeHref(" HTTP://e.com"), null);
});

test("深夜の枠は前の日の 24 時台として出す（開始の時より前のとき）", () => {
  assert.equal(P.fmtSlot("2026-12-09T00:00", 8), "12月8日(火) 24:00");
  assert.equal(P.fmtSlot("2026-12-09T01:00", 8), "12月8日(火) 25:00");
  assert.equal(P.fmtSlot("2026-12-09T08:00", 8), "12月9日(水) 8:00");
  assert.equal(P.fmtSlot("2026-12-01T00:30", 8), "11月30日(月) 24:30");
});

test("投稿の時間帯の見出しと枠の札", () => {
  assert.equal(P.slotsLabel({ start: 8, end: 25, step: 2, hours: [8, 10, 12, 14, 16, 18, 20, 22, 24] }), "投稿の時間帯8:00〜24:00・2時間おき・9本");
  assert.deepEqual(plain(P.hoursOf(8, 25, 2)), [8, 10, 12, 14, 16, 18, 20, 22, 24]);
  assert.deepEqual(plain(P.hoursOf(6, 22, 3)), [6, 9, 12, 15, 18, 21]);
  assert.equal(P.hourLabel(24), "24:00 (翌0:00)");
  assert.equal(P.hourLabel(9), "9:00");
});

test("まとめて予約の送る前の確かめ", () => {
  assert.equal(P.bulkCheck(["2026-12-08T10:00", "2026-12-08T12:00"]), null);
  assert.equal(P.bulkCheck(["2026-12-08T10:00", ""]), "空いている枠が足りません");
  assert.equal(P.bulkCheck(["2026-12-08T10:00", "2026-12-08T10:00"]), "2本に同じ日時を選択しています");
});

// ── 段階 3（SPEC_stage3 3.7・PLAN Task 10）。文言はサーバーが返す texts を使い、page.js に書かない ──
const T = { paused_band: "帯 1", check_band: "帯 2", resume: "再", show: "表" };

test("段階 3 の札：日時・Buffer の札・確認が必要・時刻切れ・出さない（色は kind で決め、文字はサーバーの値）", () => {
  const f = (s) => s;
  assert.deepEqual(plain(P.stageTags({ state: "予約済み", scheduled_at: "D", tag: "Buffer 済み", kind: "handed" }, f)), [["D", "success"], ["Buffer 済み", "info"]]);
  assert.deepEqual(plain(P.stageTags({ state: "予約済み", scheduled_at: "D", tag: null, kind: null }, f)), [["D", "success"]]);
  assert.deepEqual(plain(P.stageTags({ state: "要", scheduled_at: "D", tag: null, kind: "check" }, f)), [["D", "plain"], ["要", "warning"]]);
  assert.deepEqual(plain(P.stageTags({ state: "期", scheduled_at: null, tag: null, kind: "expired" }, f)), [["期", "plain"]]);
  assert.deepEqual(plain(P.stageTags({ state: "試", scheduled_at: "D", tag: "出", kind: "dry_run" }, f)), [["D", "plain"], ["出", "plain"]]);
  assert.deepEqual(plain(P.stageTags({ state: "却下", kind: null }, f)), [["却下", "plain"]]);
});

test("段階 3 の知らせの帯：無効なら出さない・止めている・確認が必要", () => {
  assert.deepEqual(plain(P.sendBands({ enabled: false, paused: true, check_count: 3, texts: T })), []);
  assert.deepEqual(plain(P.sendBands({ enabled: true, paused: false, check_count: 0, texts: T })), []);
  assert.deepEqual(plain(P.sendBands({ enabled: true, paused: true, check_count: 2, texts: T })),
    [{ text: T.paused_band, act: "resume", label: "再" }, { text: T.check_band, act: "show", label: "表" }]);
  assert.deepEqual(plain(P.sendBands({ enabled: true, paused: true, check_count: 0, texts: T })),
    [{ text: T.paused_band, act: "resume", label: "再" }]);  // 再開はスマートフォンの画面にも出す（2026-12-05 清水さん）
});

test("段階 3 の打ち切り：Buffer に触る操作は 75 秒", () => {
  assert.equal(P.timeoutMs("/api/send/pause", true, true), 75000);
  assert.equal(P.timeoutMs("/api/handoff/resolve", true, true), 75000);
  assert.equal(P.timeoutMs("/api/decide", true, true), 75000);
  assert.equal(P.timeoutMs("/api/schedule", true, true), 75000);
  assert.equal(P.timeoutMs("/api/handoff?id=3", false, true), 75000);
  assert.equal(P.timeoutMs("/api/decide", true, false), 10000);   // 出す機能が無効なら段階 1 のまま
  assert.equal(P.timeoutMs("/api/draft", true, true), 10000);
  assert.equal(P.timeoutMs("/api/day", false, true), 20000);
});

test("照合を受ける行は Mac の画面で unknown・error・rejected のときだけ", () => {
  assert.equal(P.canResolve({ kind: "check", handoff_state: "unknown", handoff_id: 3 }), true);
  assert.equal(P.canResolve({ kind: "check", handoff_state: "error", handoff_id: 3 }), true);
  assert.equal(P.canResolve({ kind: "check", handoff_state: "rejected", handoff_id: 3 }), true);
  assert.equal(P.canResolve({ kind: "check", handoff_state: "sending", handoff_id: 3 }), false);
  assert.equal(P.canResolve({ kind: "check", handoff_state: "unknown", handoff_id: null }), false);
  assert.equal(P.canResolve({ kind: "handed", handoff_state: "handed", handoff_id: 3 }), false);
});

test("照合の送る中身：URL を貼ったときだけ external_link を付ける（「出ていない」には付けない）", () => {
  assert.deepEqual(plain(P.resolveBody(3, "posted", " https://x.com/fsm_shimizu/status/1 ")), { handoff_id: 3, choice: "posted", external_link: "https://x.com/fsm_shimizu/status/1" });
  assert.deepEqual(plain(P.resolveBody(3, "posted_no_reply", "")), { handoff_id: 3, choice: "posted_no_reply" });
  assert.deepEqual(plain(P.resolveBody(3, "not_posted", "https://x.com/a/status/1")), { handoff_id: 3, choice: "not_posted" });
});

test("スワイプの割り当て：候補は採用と却下、採用済みは予約（既定の枠がある時）と却下（2026-12-02 清水さん）", () => {
  assert.deepEqual(plain(P.swipeActions({ state: "未確認", actions: ["adopt", "reject", "edit", "schedule"], default_slot: "2026-12-08T10:00" }, "cand")),
    { right: "adopt", left: "reject" });
  assert.deepEqual(plain(P.swipeActions({ state: "採用済み", actions: ["schedule", "undo", "edit", "reject"], default_slot: "2026-12-08T10:00" }, "adopted")),
    { right: "schedule", left: "reject" });
  assert.deepEqual(plain(P.swipeActions({ state: "採用済み", actions: ["schedule", "undo", "edit", "reject"], default_slot: null }, "adopted")),
    { right: null, left: "reject" });  // 空いている枠が無ければ予約は引けない
  assert.deepEqual(plain(P.swipeActions({ state: "時刻切れ", actions: ["schedule", "unschedule"], default_slot: "2026-12-08T10:00" }, "adopted")),
    { right: "schedule", left: null });
  assert.deepEqual(plain(P.swipeActions({ state: "予約済み", actions: ["schedule", "unschedule"], default_slot: "2026-12-08T10:00" }, "sched")),
    { right: null, left: null });
});

test("処理した後は次の投稿へ（無ければ前、どちらも無ければ null）・スワイプの向き・知らせの時間（2026-12-03 清水さん）", () => {
  assert.equal(P.nextIn([1, 2, 3], 2), 3);
  assert.equal(P.nextIn([1, 2, 3], 3), 2);
  assert.equal(P.nextIn([2], 2), null);
  assert.equal(P.swipeDir("schedule", { right: "schedule", left: "reject" }), 1);   // 予約は右（採用と同じ向き・印）
  assert.equal(P.swipeDir("reject", { right: "schedule", left: "reject" }), -1);
  assert.equal(P.swipeDir("adopt", { right: "adopt", left: "reject" }), 1);
  assert.equal(P.TOAST_MS, 4688);  // 3.75 秒の 1.25 倍
});

test("URL の追加：作成中の候補がある間だけ一覧を読み直す（2026-12-03 清水さん）", () => {
  assert.equal(P.needsPoll([{ state: "未確認" }, { state: "作成中" }]), true);
  assert.equal(P.needsPoll([{ state: "未確認" }]), false);
  assert.equal(P.ADD_POLL_MS, 30000);
});

test("今すぐ投稿：候補・採用済み・予約済みで出し、止めている間・10 分前・却下・出す機能が無効のときは出さない（2026-12-03 清水さん）", () => {
  const on = { enabled: true, paused: false };
  assert.equal(P.canPostNow({ state: "未確認", actions: ["adopt", "reject", "edit", "schedule"] }, on), true);
  assert.equal(P.canPostNow({ state: "採用済み", actions: ["schedule", "undo", "edit", "reject"] }, on), true);
  assert.equal(P.canPostNow({ state: "予約済み", actions: ["schedule", "unschedule"] }, on), true);
  assert.equal(P.canPostNow({ state: "予約済み", actions: [] }, on), false);  // 時刻まで 10 分を切った・渡している最中
  assert.equal(P.canPostNow({ state: "却下", actions: ["undo"] }, on), false);
  assert.equal(P.canPostNow({ state: "投稿済み", actions: [] }, on), false);
  assert.equal(P.canPostNow({ state: "未確認", actions: ["adopt"] }, { enabled: true, paused: true }), false);
  assert.equal(P.canPostNow({ state: "未確認", actions: ["adopt"] }, { enabled: false, paused: false }), false);
  assert.equal(P.canPostNow({ state: "未確認", actions: ["adopt"] }, null), false);
  assert.equal(P.timeoutMs("/api/post_now", true, true), 75000);  // Buffer に触るので 75 秒で打ち切る
});

test("情報源の札：manual は「手動でURLを追加」と出し、分野の「指定」は出さない（2026-12-03 清水さん）", () => {
  assert.equal(JSON.stringify(P.ctxLabels({ area: "指定", sources: ["manual"] })), JSON.stringify(["手動でURLを追加"]));
  assert.equal(JSON.stringify(P.ctxLabels({ area: "開発", sources: ["hn", "manual"] })), JSON.stringify(["開発", "hn", "手動でURLを追加"]));
  assert.equal(JSON.stringify(P.ctxLabels({ area: "開発", sources: ["hn"] })), JSON.stringify(["開発", "hn"]));
});

test("スマートフォンの採用済みのタブでは却下・予約・下書きを編集のボタンを出さない（スワイプと長押しで行う。2026-12-03 清水さん）", () => {
  assert.equal(P.showActButtons("adopted", true), false);
  assert.equal(P.showActButtons("adopted", false), true);
  assert.equal(P.showActButtons("cand", true), true);
});

test("右上のメニュー：URLを追加・プロフィール・Webサイト・(通知)・アナリティクス・ハーネスの順、投稿を止めるは有効で止めていない間だけ", () => {
  assert.equal(JSON.stringify(P.menuItems({ enabled: true, paused: false })), JSON.stringify(["add", "profile", "sources", "analytics", "harness", "pause"]));
  assert.equal(JSON.stringify(P.menuItems({ enabled: true, paused: true })), JSON.stringify(["add", "profile", "sources", "analytics", "harness"]));
  assert.equal(JSON.stringify(P.menuItems({ enabled: false, paused: false })), JSON.stringify(["add", "profile", "sources", "analytics", "harness"]));
  assert.equal(JSON.stringify(P.menuItems(null)), JSON.stringify(["add", "profile", "sources", "analytics", "harness"]));
  assert.equal(JSON.stringify(P.menuItems({ enabled: true, paused: false }, true)), JSON.stringify(["add", "profile", "sources", "notify", "analytics", "harness", "pause"]));
});

test("投稿の数字：3 桁ごとの区切り、無ければ「—」、列で並べ替え、棒の高さ（2026-12-03 清水さん「見本ok」）", () => {
  assert.equal(P.fmtNum(1284), "1,284");
  assert.equal(P.fmtNum(0), "0");
  assert.equal(P.fmtNum(null), "—");
  const posts = [{ handoff_id: 1, impressions: 5 }, { handoff_id: 2, impressions: null }, { handoff_id: 3, impressions: 90 }];
  assert.equal(JSON.stringify(P.sortPosts(posts, "impressions", -1).map((p) => p.handoff_id)), JSON.stringify([3, 1, 2]));  // 数字の無いものはいつも最後
  assert.equal(JSON.stringify(P.sortPosts(posts, "impressions", 1).map((p) => p.handoff_id)), JSON.stringify([1, 3, 2]));
  assert.equal(JSON.stringify(P.barHeights([0, 50, 100])), JSON.stringify([0, 50, 100]));
  assert.equal(JSON.stringify(P.barHeights([0, 0])), JSON.stringify([0, 0]));
});

test("アナリティクス：90 日分から 7 日・28 日を手元で切り出す（切り替えでサーバーへ取りに行かない。2026-12-03 16:28 清水さん）", () => {
  const by = Array.from({ length: 90 }, (_, i) => ({ date: `d${i}`, impressions: i === 89 ? 10 : i === 80 ? 5 : 0 }));
  by[89].date = "2026-12-03"; by[83].date = "2026-11-27"; by[82].date = "2026-11-26"; by[80].date = "2026-11-24"; by[62].date = "2026-11-06";
  const d90 = { connected: true, last_ok_at: null, days: 90, by_day: by, totals: {},
    posts: [{ posted_at: "2026-12-03T10:00", impressions: 10, likes: 1 }, { posted_at: "2026-11-24T09:00", impressions: 5, likes: null }] };
  const d7 = P.sliceAnalytics(d90, 7);
  assert.equal(d7.days, 7);
  assert.equal(d7.by_day.length, 7);
  assert.equal(d7.by_day[0].date, "2026-11-27");
  assert.equal(d7.posts.length, 1);
  assert.equal(d7.totals.impressions, 10);
  assert.equal(d7.totals.likes, 1);
  const d28 = P.sliceAnalytics(d90, 28);
  assert.equal(d28.posts.length, 2);
  assert.equal(d28.totals.impressions, 15);
  assert.equal(P.sliceAnalytics(d90, 90), d90);
});

test("棒の単位（日・週・月）とフォロワーの増減", () => {
  assert.equal(P.unitKey("2026-12-04", "week"), "2026-11-30"); // 木曜 → その週の月曜
  assert.equal(P.unitKey("2026-11-30", "week"), "2026-11-30");
  assert.equal(P.unitKey("2026-12-06", "week"), "2026-11-30"); // 日曜は前の月曜の週
  assert.equal(P.unitKey("2026-12-04", "month"), "2026-12-01");
  assert.equal(P.unitKey("2026-12-04", "day"), "2026-12-04");
  const days = ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"].map((date, i) => ({ date, impressions: i + 1 }));
  const f = { base: { day: "2026-11-20", count: 100 }, by_day: [{ day: "2026-11-29", count: 103 }, { day: "2026-12-02", count: 101 }] };
  const w = P.unitSeries(days, f, "week");
  assert.deepEqual(plain(w.map((x) => [x.key, x.impressions, x.followers])), [["2026-11-23", 3, 3], ["2026-11-30", 12, -2]]);
  const d = P.unitSeries(days, f, "day");
  assert.deepEqual(plain(d.map((x) => x.followers)), [null, 3, null, null, -2]); // 取っていない日は null
  const m = P.unitSeries(days, { base: null, by_day: [{ day: "2026-11-29", count: 50 }, { day: "2026-12-01", count: 55 }] }, "month");
  assert.deepEqual(plain(m.map((x) => [x.key, x.followers])), [["2026-11-01", 0], ["2026-12-01", 5]]); // 起点が無ければ取り始めた日の数
  assert.deepEqual(plain(P.followerCard(f)), { now: 101, delta: 1 });
  assert.deepEqual(plain(P.followerCard({ base: null, by_day: [] })), { now: null, delta: null });
  assert.deepEqual(plain([P.fmtDelta(3), P.fmtDelta(-2), P.fmtDelta(0), P.fmtDelta(1200)]), ["+3", "-2", "0", "+1,200"]);
  const d90 = { days: 90, by_day: [{ date: "2026-11-01", impressions: 0 }, { date: "2026-12-01", impressions: 0 }], posts: [], totals: {},
    followers: { base: null, by_day: [{ day: "2026-11-01", count: 10 }, { day: "2026-12-01", count: 12 }] } };
  const s = P.sliceAnalytics(d90, 1);
  assert.deepEqual(plain(s.followers), { base: { day: "2026-11-01", count: 10 }, by_day: [{ day: "2026-12-01", count: 12 }] });
});

test("引いて更新は一番上で下向きに縦が勝つときだけ（横はカードのスワイプに任せる）", () => {
  assert.equal(P.pullDecide(3, 8, 0), null); // 10px までは決めない
  assert.equal(P.pullDecide(2, 30, 0), "pull");
  assert.equal(P.pullDecide(2, 30, -12), "pull"); // iOS の引っぱり中の負の scrollTop
  assert.equal(P.pullDecide(2, 30, 1), "none"); // 一番上でない
  assert.equal(P.pullDecide(2, -30, 0), "none"); // 上向き
  assert.equal(P.pullDecide(30, 20, 0), "none"); // 横が勝つ（カードのスワイプ）
  assert.equal(P.pullDecide(20, 24, 0), "none"); // 縦が 1.2 倍に届かない
  assert.equal(P.pullDist(0), 0);
  assert.equal(P.pullDist(2 * P.PULL_TH), P.PULL_TH); // 指の半分で下りる
  assert.equal(P.pullDist(1000), P.PULL_TH * 1.5); // 止まる
});
