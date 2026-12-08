// x-curator の確認画面（SPEC 3.7）。外から来た文字と LLM の出力と入力は textContent か value でだけ入れる（3.7.1）。
// 状態と受けられる操作と「今」は GET /api/day の値を使い、端末の時計と自前の状態の表は使わない。
(function () {
  "use strict";

  // ── 純粋な関数（tests/js/page.test.mjs が DOM の無い文脈で検査する） ──
  const WD = "日月火水木金土";
  const MAX = 700;
  const STALE = "ほかの画面で編集されました。再読み込みしてください。";
  const SAVE_FAIL = "保存できませんでした。もう一度お試しください。";
  const NO_REPLY = "応答がありませんでした。保存されたかを確認してから、もう一度お試しください。";
  const LOAD_FAIL = "読み込めませんでした";
  const count = (s) => [...s].length;

  function segments(text, marks) {
    // marks の start・end はコードポイントの番号（サーバーの draft.numbers と同じ）
    const cps = Array.from(text);
    const sorted = [...marks].sort((a, b) => a.start - b.start);
    const out = []; let pos = 0;
    for (const m of sorted) {
      if (m.start < pos) continue;
      if (m.start > pos) out.push({ text: cps.slice(pos, m.start).join("") });
      out.push({ text: cps.slice(m.start, m.end).join(""), cls: m.cls, tip: m.tip });
      pos = m.end;
    }
    if (pos < cps.length) out.push({ text: cps.slice(pos).join("") });
    return out;
  }

  function fmtSlot(s, start = 0) {
    // "YYYY-MM-DDTHH:MM"（日本時間）をそのまま読み、端末の時間帯を通さない。
    // 投稿の時間帯の開始の時（start）より前の深夜は、前の日の 24 時台として出す（SPEC 3.7.2）
    const [d, t] = s.split("T"); const [y, m, day] = d.split("-").map(Number);
    let [hh, mm] = t.split(":").map(Number);
    let dt = new Date(Date.UTC(y, m - 1, day));
    if (hh < start) { dt = new Date(dt.getTime() - 86400000); hh += 24; }
    return `${dt.getUTCMonth() + 1}月${dt.getUTCDate()}日(${WD[dt.getUTCDay()]}) ${hh}:${String(mm).padStart(2, "0")}`;
  }

  const hoursOf = (start, end, step) => { const out = []; for (let h = start; h <= end && step > 0; h += step) out.push(h); return out; };
  const hourLabel = (h) => (h < 24 ? `${h}:00` : `${h}:00 (翌${h - 24}:00)`);
  const slotsLabel = (s) => `投稿の時間帯${s.hours[0]}:00〜${s.hours[s.hours.length - 1]}:00・${s.step}時間おき・${s.hours.length}本`;

  function bulkCheck(values) {
    if (values.some((v) => !v)) return "空いている枠が足りません";
    if (new Set(values).size !== values.length) return "2本に同じ日時を選択しています";
    return null;
  }

  function preCheck(when, now, others, n) {
    if (!when || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(when)) return "日時を選択してください";
    if (when <= now) return "今より後の日時を選択してください";
    if (others.includes(when)) return "この日時にはほかの予約があります";
    if (n > MAX) return "700字を超えています";
    return null;
  }

  // 「今日の実行がまだありません」は出さない（2026-12-04 清水さん「基本的にここの表示はいらなさそう」）。失敗だけを知らせる
  function banners(b, day) {
    const out = [];
    if (!b.today_ok && b.last_status === "failed" && b.last_started && b.last_started.startsWith(day)) {
      const [h, mi] = b.last_started.slice(11).split(":");
      out.push(`${Number(h)}:${mi}の実行に失敗しました`);
    }
    if (b.candidates > 0 && b.drafts === 0) out.push("下書きを生成できませんでした");
    return out;
  }

  const safeHref = (u) => (typeof u === "string" && /^https?:\/\//.test(u) ? u : null);

  // ── 段階 3（SPEC_stage3 3.7）。文言はサーバーの send.texts と候補の state・tag の値を出し、ここには書かない（PLAN J6） ──

  /**
   * 候補の札。色は kind（サーバーが決めた種類）で決め、文字は state・tag の値をそのまま出す。
   * @param {{state: string, scheduled_at?: string|null, tag?: string|null, kind?: string|null}} c
   * @param {(s: string) => string} fmt 予約の日時の表示
   * @returns {Array<[string, string]>} [文字, 色（success・info・warning・plain）] の並び
   */
  function stageTags(c, fmt) {
    const when = c.scheduled_at ? fmt(c.scheduled_at) : null;
    if (c.kind === "check") return [...(when ? [[when, "plain"]] : []), [c.state, "warning"]];
    if (c.kind === "expired") return [[c.state, "plain"]];
    if (c.kind === "dry_run") return [...(when ? [[when, "plain"]] : []), [c.tag, "plain"]];
    if (c.state === "予約済み" || c.state === "投稿済み") return [...(when ? [[when, "success"]] : []), ...(c.tag ? [[c.tag, "info"]] : [])];
    if (c.state === "却下") return [["却下", "plain"]];
    if (c.state === "作成中") return [["作成中", "plain"]];
    return [];
  }

  /**
   * 知らせの帯（止めている・確認が必要）。再開は Mac とスマートフォンの両方の画面で出す（2026-12-05 清水さん）。
   * @param {{enabled: boolean, paused: boolean, check_count: number, texts: Object<string, string>}} send
   * @returns {Array<{text: string, act: string|null, label: string|null}>}
   */
  function sendBands(send) {
    if (!send || !send.enabled) return [];
    const out = [];
    if (send.paused) out.push({ text: send.texts.paused_band, act: "resume", label: send.texts.resume });
    if (send.check_count > 0) out.push({ text: send.texts.check_band, act: "show", label: send.texts.show });
    return out;
  }

  const BUFFER_PATHS = ["/api/send/pause", "/api/send/resume", "/api/handoff/resolve", "/api/handoff", "/api/decide", "/api/schedule", "/api/post_now"];
  /**
   * 要求の打ち切り（ミリ秒）。出す機能が有効な間、Buffer に触りうる操作は 75 秒（排他の 30 秒＋Buffer の 20 秒 × 2）。
   * @param {string} path @param {boolean} isPost @param {boolean} stage3
   * @returns {number}
   */
  function timeoutMs(path, isPost, stage3) {
    if (stage3 && BUFFER_PATHS.includes(path.split("?")[0])) return 75000;
    return isPost ? 10000 : 20000;
  }

  /**
   * 照合の面を出すか（最新の受け渡しの行が unknown・error・rejected のときだけ。Mac とスマートフォンの両方。3.6）。
   * @param {{kind?: string|null, handoff_state?: string|null, handoff_id?: number|null}} c
   * @returns {boolean}
   */
  const canResolve = (c) => Boolean(c.kind === "check" && ["unknown", "error", "rejected"].includes(c.handoff_state) && c.handoff_id != null);

  /** Buffer の dueAt（UTC）を日本時間の「M/D H:MM」にする。 @param {string|null} iso @returns {string} */
  function fmtDue(iso) {
    if (!iso) return "―";
    const d = new Date(iso); if (isNaN(d)) return "―";
    const p = Object.fromEntries(new Intl.DateTimeFormat("ja-JP", { timeZone: "Asia/Tokyo", month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit", hour12: false }).formatToParts(d).map((x) => [x.type, x.value]));
    return `${p.month}/${p.day} ${p.hour}:${p.minute}`;
  }

  /**
   * 照合の送る中身。貼った URL は「X に出ている」「投稿だけ X に出ている」のときだけ external_link に付ける（3.6）。
   * @param {number} hid @param {string} choice @param {string} url
   * @returns {{handoff_id: number, choice: string, external_link?: string}}
   */
  function resolveBody(hid, choice, url) {
    const u = (url || "").trim();
    return choice !== "not_posted" && u ? { handoff_id: hid, choice, external_link: u } : { handoff_id: hid, choice };
  }

  /**
   * スワイプの割り当て（2026-12-02 清水さん）。候補のタブは右で採用・左で却下、採用済みのタブは右で予約（既定の枠がある時）・左で却下。
   * @param {{state: string, actions: string[], default_slot?: string|null}} c @param {string} tab
   * @returns {{right: string|null, left: string|null}}
   */
  function swipeActions(c, tab) {
    const has = (a) => c.actions.includes(a);
    if (tab === "cand") return { right: has("adopt") ? "adopt" : null, left: has("reject") ? "reject" : null };
    if (tab === "adopted") return { right: has("schedule") && c.default_slot ? "schedule" : null, left: has("reject") ? "reject" : null };
    return { right: null, left: null };
  }

  /** 処理した後に選ぶ投稿：並びで次、無ければ前、どちらも無ければ null（2026-12-03 清水さん）。 @param {number[]} ids @param {number} id @returns {number|null} */
  function nextIn(ids, id) {
    const i = ids.indexOf(id);
    if (i < 0) return ids.length ? ids[0] : null;
    return ids[i + 1] ?? ids[i - 1] ?? null;
  }
  /** スワイプで決まった判断の飛ぶ向き：右の判断（採用・予約）は右、左（却下）は左。 @returns {number} */
  const swipeDir = (action, sw) => (action === sw.right ? 1 : -1);
  /**
   * 引いて更新（2026-12-04 17:21 清水さん「最上部で下スワイプでこうしんがかかるようにして」）。iOS のホーム画面のアプリには Safari の引いて更新が無い。
   * 指が 10px 動いた時点で 1 回だけ決める：一番上にいて、下向きで縦が勝てば引く（"pull"）。横が勝てばカードのスワイプに任せる（カードと同じ 1.2 倍の比で裏返し）。
   * @param {number} dx @param {number} dy 指の動き（下が正） @param {number} top 箱の scrollTop（iOS は引っぱり中に負になる）
   * @returns {"pull"|"none"|null} null はまだ決めない
   */
  function pullDecide(dx, dy, top) {
    if (Math.abs(dx) <= 10 && Math.abs(dy) <= 10) return null;
    return top <= 0 && dy > 0 && dy > Math.abs(dx) * 1.2 ? "pull" : "none";
  }
  const PULL_TH = 64; // 印がこの距離まで下りたら、離したときに読み直す
  /** 指の動きを印の下がる距離に直す（半分の重さで、しきい値の 1.5 倍で止める）。 @param {number} dy @returns {number} */
  const pullDist = (dy) => Math.max(0, Math.min(PULL_TH * 1.5, dy * 0.5));

  const TOAST_MS = 4688; // 成功の知らせは 3.75 秒の 1.25 倍（2026-12-03 清水さん「元に戻すの表示時間を1.25倍にして」）

  /** 作成中の候補（URL を渡して足した記事）がある間だけ一覧を読み直す（2026-12-03 清水さん）。 @param {{state: string}[]} list @returns {boolean} */
  const needsPoll = (list) => list.some((c) => c.state === "作成中");
  const ADD_POLL_MS = 30000;

  /**
   * 「今すぐ投稿」のボタンを出すか（2026-12-03 清水さん）。候補（未確認）・採用済み・予約済みで、出す機能が有効で止めていない間。
   * 予約済みは予約の更新ができる間だけ（時刻まで 10 分を切ったものと渡している最中のものは actions に schedule が無い）。
   * @param {{state: string, actions: string[]}} c @param {{enabled: boolean, paused: boolean}|null} send @returns {boolean}
   */
  const canPostNow = (c, send) => Boolean(send && send.enabled && !send.paused) &&
    (c.state === "未確認" || c.state === "採用済み" || (c.state === "予約済み" && c.actions.includes("schedule")));

  /**
   * 日付の横の札（分野と情報源）。情報源の manual は「手動でURLを追加」と出し、手動で足した記事の分野「指定」は出さない（2026-12-03 清水さん）。
   * @param {{area: string, sources: string[]}} c @returns {string[]}
   */
  const ctxLabels = (c) => [...(c.area === "指定" ? [] : [c.area]), ...c.sources.map((s) => (s === "manual" ? "手動でURLを追加" : s))];

  /**
   * 右の面の却下・予約・下書きを編集のボタンを出すか。スマートフォンの採用済みのタブではスワイプと長押しで行うので出さない（2026-12-03 清水さん）。
   * @param {string} tab @param {boolean} isMobile @returns {boolean}
   */
  const showActButtons = (tab, isMobile) => !(isMobile && tab === "adopted");

  /**
   * 右上のメニューの項目（2026-12-03 清水さん）。URL の追加とアナリティクスはいつも、「投稿を止める」は出す機能が有効で止めていない間だけ。
   * @param {{enabled: boolean, paused: boolean}|null|undefined} send @returns {string[]}
   */
  // 通知（notify）は端末が通知を受けられるとき（ホーム画面のアプリ）だけ出す（2026-12-04 清水さん「推奨どおりで」。SPEC_notify）
  const menuItems = (send, canPush = false) => [
    "add",
    "profile",
    "sources",
    ...(canPush ? ["notify"] : []),
    "analytics",
    "harness",
    ...(send && send.enabled && !send.paused ? ["pause"] : []),
  ];

  /** 数字の見せ方（3 桁ごとの区切り。無ければ「—」）。 @param {number|null|undefined} n @returns {string} */
  const fmtNum = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

  /**
   * ダッシュボードの「投稿」の表の並べ替え。数字の無い記事は向きに関わらずいつも最後。
   * @param {Object[]} posts @param {string} key @param {number} dir 1 は小さい順、-1 は大きい順 @returns {Object[]}
   */
  const sortPosts = (posts, key, dir) => [...posts].sort((a, b) => {
    const x = a[key], y = b[key];
    if (x == null && y == null) return 0;
    if (x == null) return 1;
    if (y == null) return -1;
    return x < y ? -dir : x > y ? dir : 0;
  });

  /** 棒の高さ（最大を 100 とする百分率）。 @param {number[]} vals @returns {number[]} */
  const barHeights = (vals) => { const m = Math.max(0, ...vals); return vals.map((v) => (m ? Math.round((v / m) * 100) : 0)); };

  /**
   * 90 日分の材料から 7 日・28 日を手元で切り出す（期間を切り替えるたびにサーバーへ取りに行かない。2026-12-03 16:28 清水さん「読み込みが遅い」）。
   * by_day は最後の days 日、posts は出た日がその範囲のもの、totals は posts の最新の数字の和（null は 0。CONTRACT 7.2 と同じ数え方）。
   * @param {{days: number, by_day: {date: string, impressions: number}[], posts: Object[]}} d90 @param {number} days @returns {Object}
   */
  function sliceAnalytics(d90, days) {
    if (days >= d90.days) return d90;
    const by = d90.by_day.slice(-days), first = by.length ? by[0].date : "";
    const posts = d90.posts.filter((p) => p.posted_at.slice(0, 10) >= first);
    const keys = ["impressions", "likes", "reposts", "replies", "bookmarks", "link_clicks", "profile_clicks", "engagements"];
    const totals = Object.fromEntries(keys.map((k) => [k, posts.reduce((a, p) => a + (p[k] || 0), 0)]));
    // フォロワー数は期間の中の行と、期間の前の最後の 1 行（増減の起点）に切り直す
    const f = d90.followers || { base: null, by_day: [] };
    const all = [...(f.base ? [f.base] : []), ...f.by_day];
    const before = all.filter((r) => r.day < first);
    const followers = { base: before.length ? before[before.length - 1] : null, by_day: all.filter((r) => r.day >= first) };
    return { ...d90, days, by_day: by, posts, totals, followers };
  }

  /**
   * 日付（YYYY-MM-DD）が入る単位の頭の日。週は月曜はじまり、月は 1 日（2026-12-04 清水さん「週次/月次のビュー」）。
   * @param {string} date @param {"day"|"week"|"month"} unit @returns {string}
   */
  function unitKey(date, unit) {
    if (unit === "month") return date.slice(0, 8) + "01";
    if (unit !== "week") return date;
    const d = new Date(date + "T00:00:00Z"); d.setUTCDate(d.getUTCDate() - ((d.getUTCDay() + 6) % 7));
    return d.toISOString().slice(0, 10);
  }

  /**
   * 期間の日の並び（by_day）を単位ごとにまとめる。インプレッションは和、フォロワーは単位の中の最後の数と、その前の数との差。
   * フォロワーの数が 1 つも無い単位の増減は null。最初の差の起点は base（期間の前の最後の数）、無ければ取り始めた日の数。
   * @param {{date: string, impressions: number}[]} byDay
   * @param {{base: {day: string, count: number}|null, by_day: {day: string, count: number}[]}} followers
   * @param {"day"|"week"|"month"} unit
   * @returns {{key: string, impressions: number, followers: number|null}[]}
   */
  function unitSeries(byDay, followers, unit) {
    const out = [], idx = new Map();
    for (const x of byDay) {
      const k = unitKey(x.date, unit);
      if (!idx.has(k)) { idx.set(k, out.length); out.push({ key: k, impressions: 0, followers: null, last: null }); }
      out[idx.get(k)].impressions += x.impressions || 0;
    }
    const f = followers || { base: null, by_day: [] };
    for (const r of f.by_day) { const i = idx.get(unitKey(r.day, unit)); if (i != null) out[i].last = r.count; }
    let prev = f.base ? f.base.count : f.by_day.length ? f.by_day[0].count : null;
    for (const b of out) { if (b.last != null) { b.followers = prev == null ? null : b.last - prev; prev = b.last; } }
    return out.map(({ key, impressions, followers: fl }) => ({ key, impressions, followers: fl }));
  }

  /**
   * フォロワーのカード：今の数と、期間の中の増減（起点は base、無ければ取り始めた日の数）。数が無ければ null。
   * @param {{base: {count: number}|null, by_day: {count: number}[]}} f @returns {{now: number|null, delta: number|null}}
   */
  function followerCard(f) {
    const rows = (f && f.by_day) || [];
    if (!rows.length) return { now: null, delta: null };
    const now = rows[rows.length - 1].count, from = f.base ? f.base.count : rows[0].count;
    return { now, delta: now - from };
  }

  /** 増減の表示（+3・-2・0）。 @param {number} n @returns {string} */
  const fmtDelta = (n) => (n > 0 ? "+" : n < 0 ? "-" : "") + fmtNum(Math.abs(n));

  globalThis.XCPure = { sliceAnalytics, unitKey, unitSeries, followerCard, fmtDelta, fmtNum, sortPosts, barHeights, menuItems, ctxLabels, showActButtons, canPostNow, needsPoll, ADD_POLL_MS, swipeActions, nextIn, swipeDir, pullDecide, pullDist, PULL_TH, TOAST_MS, count, segments, fmtSlot, preCheck, banners, safeHref, hoursOf, hourLabel, slotsLabel, bulkCheck,
    stageTags, sendBands, timeoutMs, canResolve, fmtDue, resolveBody };
  if (typeof document === "undefined") return;

  // ── 画面 ──
  const qs = new URLSearchParams(location.search);
  const testToken = qs.get("k"); // 試験の口だけ。本番は合言葉が cookie にある
  let data = null, tab = ["adopted", "sched", "posted"].includes(qs.get("tab")) ? qs.get("tab") : "cand", sel = null, editing = null, busy = false, busyKey = null;
  let onlyDay = null, calMonth = null; // カレンダーで選んだ日（null は今日）と、カレンダーに出している月（YYYY-MM）。候補はいつも 1 日分
  const picked = new Set(); // まとめて予約で選んだ候補
  const fs = (s) => fmtSlot(s, data ? data.slots.start : 0);
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const btn = (label, cls, fn) => {
    const b = el("button", "btn ds-btn " + cls, label);
    b.type = "button";
    const v = cls.includes("ds-btn-primary") ? "primary" : cls.includes("ds-btn-danger") ? "destructive"
      : cls.includes("ds-btn-quiet") ? "ghost" : "outline";
    b.dataset.variant = v;
    b.dataset.size = "sm";
    b.addEventListener("click", fn);
    return b;
  };
  const wrap = (...kids) => { const w = el("div", "c-wrap"); w.append(...kids); return w; };
  const today = () => (data ? data.now.slice(0, 10) : "");
  const stage3 = () => Boolean(data && data.send && data.send.enabled);
  const texts = () => (data && data.send ? data.send.texts : {});
  const resolveCache = new Map(); // 照合の面の材料（GET /api/handoff は Buffer を読むので数秒かかる。開くたびに 1 回だけ読む）

  // 返事の返らない要求は打ち切る（送るのは 10 秒・読むのは 20 秒）。打ち切りと通信の失敗は例外で返る
  async function api(path, body) {
    const headers = body ? { "Content-Type": "application/json" } : {};
    if (testToken) headers["X-Curator-Test-Token"] = testToken;
    const ac = new AbortController(); const t = setTimeout(() => ac.abort(), timeoutMs(path, Boolean(body), stage3()));
    try {
      const r = await fetch(path, { method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined, credentials: "same-origin", signal: ac.signal });
      let js = null; try { js = await r.json(); } catch (_) { /* 本文の無い応答 */ }
      return { status: r.status, js };
    } finally { clearTimeout(t); }
  }

  async function load() {
    const d = data ? data.now.slice(0, 10) : "";
    const qs = new URLSearchParams(); if (d) qs.set("d", d); if (onlyDay) qs.set("only", onlyDay);
    let r; try { r = await api("/api/day" + (qs.toString() ? "?" + qs : "")); } catch (_) { r = { status: 0, js: null }; }
    if (r.status === 403 && r.js && r.js.reason === "pair") { pairView(); return; }
    if (r.status !== 200) {
      if (data) { fail(LOAD_FAIL, true); return; }
      // 初めの読み込みの失敗は、空の状態と分けて右の面に出す（白紙のままにしない）
      const box = el("div", "ds-empty load-fail"); box.append(el("p", null, LOAD_FAIL), btn("再読み込み", "ds-btn-secondary", () => { $("preview").replaceChildren(spinner()); load(); }));
      $("preview").replaceChildren(box); return;
    }
    data = r.js;
    if (data && data.profile && data.profile.name) ME = data.profile;
    if (bootVersion === undefined) bootVersion = data.version || null; // 開いたときの配置の版（引いて更新で変わっていたらページごと読み込み直す）
    if (!d && data.day !== data.now.slice(0, 10)) return load();
    render();
    // 開いたとき・読み込み直したときは一番上から（描画で背が伸びた後にもう一度置く）
    // iOS が読み込みの後に位置を戻す場合に備えて、少し後にもう一度置く
    if (!d) { toTop(); requestAnimationFrame(toTop); setTimeout(toTop, 300); }
    if (!d) setTimeout(prefetchAnalytics, 1500); // 開く前に取っておく（開くときに待たせない）
  }

  // 一番上に置く。スマートフォンは .split、PC は一覧（.side）と詳細（#preview）がそれぞれ送られる（2026-12-03 17:13 清水さん）
  function toTop() {
    for (const e of document.querySelectorAll(".split, .side, #preview")) e.scrollTop = 0;
    window.scrollTo(0, 0);
  }

  // 送る。押したボタン（key）だけに処理中の印を出し、ほかのボタンの見た目は変えない（二重に送らない守りは busy が持つ）。
  // 失敗は onFail があれば面の中へ、無ければ失敗のトーストへ出す。版のずれと打ち切りは「再読み込み」を付ける
  async function post(path, body, onFail, key) {
    if (busy) return null;
    busy = true; busyKey = key || null; render();
    let msg = SAVE_FAIL, cid = null, reload = false;
    try {
      const r = await api(path, body);
      if (r.status === 200) return r.js;
      if ((r.status === 409 || r.status === 400) && r.js && r.js.reason && !/^[\x00-\x7f]*$/.test(r.js.reason)) { msg = r.js.reason; cid = r.js.candidate_id; }
      else if (r.status === 409) msg = STALE;
      reload = r.status === 409;
    } catch (e) {
      // 段階 3 で Buffer に触る操作の打ち切りは、押し直しを促さない文にする（Buffer に届いたかもしれないため。3.7）
      if (e && e.name === "AbortError") { msg = timeoutMs(path, true, stage3()) === 75000 ? texts().timeout : NO_REPLY; reload = true; }
    } finally { busy = false; busyKey = null; }
    if (onFail) onFail(msg, cid); else fail(msg, reload);
    return null;
  }

  const fail = (msg, reload) => toast(msg, { kind: "error", action: reload ? { label: "再読み込み", fn: load } : null });
  const spinner = () => { const s = el("span", "ds-spinner"); s.setAttribute("role", "status"); s.setAttribute("aria-label", "読み込み中"); return s; };
  const busyBtn = (b, key) => { if (busyKey && busyKey === key) b.setAttribute("aria-busy", "true"); return b; };
  const svgIcon = (d, cls) => {
    const NS = "http://www.w3.org/2000/svg"; const s = document.createElementNS(NS, "svg"); s.setAttribute("viewBox", "0 0 16 16"); s.setAttribute("aria-hidden", "true");
    if (cls) s.setAttribute("class", cls);
    const path = document.createElementNS(NS, "path"); path.setAttribute("d", d); s.append(path); return s;
  };

  const all = () => [...data.candidates, ...data.adopted, ...data.scheduled, ...data.posted];
  const find = (id) => all().find((c) => c.id === id);
  const can = (c, a) => c.actions.includes(a);

  // 確認の面（.ds-dialog）。問いは左、ボタンは右に「キャンセル」「確定の語」。確定にフォーカスを置き Enter で実行できる（commentor 2026-11-26）。
  // Esc・背面の外は取り消し。ほかの面の上にも重なる（showModal は後に開いたものが上）
  function ask(q, okLabel, note, okCls = "ds-btn-danger") {
    return new Promise((resolve) => {
      const d = el("dialog", "ds-dialog"); d.setAttribute("aria-label", q);
      const no = btn("キャンセル", "ds-btn-quiet", () => d.close("no"));
      const yes = btn(okLabel, okCls, () => d.close("yes"));
      const acts = el("div", "ds-row dialog-acts"); acts.append(no, yes);
      d.append(el("p", "ds-dialog-q", q)); if (note) d.append(el("p", "ds-dialog-note", note));
      d.append(acts); document.body.append(d);
      d.addEventListener("close", () => { resolve(d.returnValue === "yes"); d.remove(); });
      d.addEventListener("click", (e) => { if (e.target === d) d.close("no"); });
      d.showModal(); yes.focus();
    });
  }
  const LEAVE_Q = "保存していない変更があります。破棄しますか？";
  async function confirmLeave() {
    if (!editing || !editing.dirty()) return true;
    return ask(LEAVE_Q, "破棄");
  }

  const TAG_CLS = { success: "ds-tag ds-tag-success", info: "ds-tag ds-tag-info", warning: "ds-tag ds-tag-warning", plain: "ds-tag" };
  const stateTags = (c) => stageTags(c, fs).map(([t, k]) => el("span", TAG_CLS[k], t));

  function render() {
    if (!data) return;
    // 左上の日付はカレンダーを開くボタン。候補はいつもこの日の 1 日分（2026-12-02 清水さん）
    $("day").replaceChildren(el("span", null, fmtSlot((onlyDay || data.day) + "T00:00").split("(")[0]), svgIcon("M4 6l4 4 4-4", "day-chev"));
    $("meta").textContent = data.last_success ? "最終更新" + fmtSlot(data.last_success) : ""; // 日付も出す（2026-12-02 清水さん）
    const bs = banners(data.banner, today());
    $("banners").replaceChildren(...bs.map((t) => {
      const b = el("div", "ds-banner ds-banner-warning"); b.setAttribute("role", "status");
      const tx = el("span", "ds-banner-text"); tx.append(el("span", "ds-banner-title", t)); b.append(tx); return b;
    }), ...sendBands(data.send).map((s) => {
      // 段階 3 の知らせの帯：止めている（理由と「投稿を再開」）・確認が必要（件数と、押すとその候補を開く）
      const b = el("div", "ds-banner " + (s.act === "show" ? "ds-banner-info" : "ds-banner-warning")); b.setAttribute("role", "status");
      const tx = el("span", "ds-banner-text"); tx.append(el("span", "ds-banner-title", s.text)); b.append(tx);
      if (s.act === "resume") b.append(busyBtn(btn(s.label, "ds-btn-secondary", async () => { if (await post("/api/send/resume", {}, null, "resume")) await load(); else render(); }), "resume"));
      if (s.act === "show") b.append(btn(s.label, "ds-btn-quiet", async () => {
        const f = data.scheduled.find((c) => c.kind === "check");
        if (f && (await confirmLeave())) { tab = "sched"; sel = f.id; editing = null; render(); }
      }));
      return b;
    }), ...(data.pair_pending || []).map((code) => {
      // スマートフォンの登録の申し込み（SPEC 3.6.1）。スマートフォンに出ている番号と同じなら許可する
      const b = el("div", "ds-banner pair-ask"); b.setAttribute("role", "status");
      const tx = el("span", "ds-banner-text"); tx.append(el("span", "ds-banner-title", `スマートフォンの登録${code}`));
      const ok = busyBtn(btn("許可", "ds-btn-secondary", async () => { if (await post("/api/pair/approve", { code }, null, "approve:" + code)) { toast("登録を許可しました"); await load(); } else render(); }), "approve:" + code);
      b.append(tx, ok); return b;
    }));
    // 候補 → 採用済み → 予約済み → 投稿済み の 4 つのタブ（SPEC 3.7.2）
    const lists = { cand: data.candidates, adopted: data.adopted, sched: data.scheduled, posted: data.posted };
    const nCand = data.candidates.filter((c) => c.state !== "却下").length;
    $("tabs").replaceChildren(tabBtn("cand", `候補${nCand}`), tabBtn("adopted", `採用済み${data.adopted.length}`),
      tabBtn("sched", `予約済み${data.scheduled.length}`), tabBtn("posted", `投稿済み${data.posted.length}`)); // 数との空きは text-autospace が付ける（G27）
    const shown = lists[tab];
    // 開いたときは未確認の先頭から。候補のタブで未確認が残っていなければ、どれも選ばずに「以上です」を出す。送っている間は選び直さない
    const allDone = tab === "cand" && shown.length > 0 && !shown.some((c) => c.state === "未確認");
    if (!busy && !shown.some((c) => c.id === sel)) { const f = shown.find((c) => c.state === "未確認") || (allDone ? null : shown[0]); sel = f ? f.id : null; editing = null; }
    if (!$("menu-btn")) $("meta").after(menuBox()); // 右上のメニュー（投稿を止める・URL を追加。2026-12-03 清水さん）
    clearTimeout(pollTimer);
    if (needsPoll(data.candidates)) pollTimer = setTimeout(() => { if (!busy && !editing) load(); }, ADD_POLL_MS);
    const list = $("list"); list.replaceChildren();
    const empty = { cand: "確認する候補はありません", adopted: "採用した候補はありません", sched: "予約はありません", posted: "投稿はまだありません" };
    if (!shown.length) list.append(el("div", "ds-empty", empty[tab]));
    // まとめて予約：採用済みのタブだけ、行の左の印で選ぶ
    const pickable = tab === "adopted" ? shown.filter((c) => can(c, "schedule")) : [];
    for (const id of [...picked]) if (!pickable.some((c) => c.id === id)) picked.delete(id);
    $("bulk").hidden = tab !== "adopted" || pickable.length === 0;
    const all = $("pick-all");
    all.checked = pickable.length > 0 && picked.size === pickable.length;
    all.indeterminate = picked.size > 0 && picked.size < pickable.length;
    $("bulk-go").textContent = `まとめて予約${picked.size}`; $("bulk-go").disabled = picked.size === 0; // 選んでいない間だけ押せない（必要な入力が無い）
    // 投稿済みは一覧だけ（行を押しても詳細を開かない。2026-12-03 清水さん）。行に出た日時・分野と情報源・本文の頭・X の投稿へのリンクを載せる
    const listOnly = tab === "posted";
    document.querySelector(".split").classList.toggle("list-only", listOnly);
    if (listOnly) { sel = null; editing = null; }
    for (const c of shown) {
      if (listOnly) { list.append(postedRow(c)); continue; }
      const row = el("div", "li-row" + (c.state === "却下" ? " li-rejected" : ""));
      if (tab === "adopted") {
        const cb = el("input", "li-pick"); cb.type = "checkbox"; cb.setAttribute("aria-label", `選択: ${c.draft ? c.draft.text.split("\n")[0] : c.title}`);
        cb.checked = picked.has(c.id); cb.disabled = !can(c, "schedule");
        cb.addEventListener("change", () => { if (cb.checked) picked.add(c.id); else picked.delete(c.id); render(); });
        const hit = el("label", "li-pick-hit"); hit.append(cb); // 押せる範囲を行の高さ × 44px に広げる
        row.append(hit);
      }
      const b = el("button", "li"); b.type = "button"; b.setAttribute("aria-current", String(c.id === sel));
      const top = el("span", "li-top");
      top.append(el("span", "li-ctx", ctxLabels(c).join("・") + (c.day !== today() ? `・${Number(c.day.slice(5, 7))}/${Number(c.day.slice(8))}` : "")));
      const tags = stateTags(c); if (tags.length) { const box = el("span", "li-tags"); box.append(...tags); top.append(box); }
      const head = c.draft ? c.draft.text.split("\n")[0] : c.title;
      const h = el("span", "li-head", head); h.title = head; b.append(top, h);
      b.addEventListener("click", async () => { if (c.id !== sel && (await confirmLeave())) { sel = c.id; editing = null; render(); } });
      row.append(b);
      list.append(row);
    }
    document.querySelector(".split").classList.remove("loading");
    $("meta").title = data.version ? "版 " + data.version.slice(0, 7) : ""; // 配置の版は見なくても困らないので補足に置く
    const pane = $("preview"); pane.replaceChildren();
    let jump = false;
    if (pane.dataset.sel !== String(sel)) {
      // 別の候補を開いたら詳細を先頭から。スマートフォンはページ全体が送られるので、詳細の頭が画面の上に隠れていたら頭まで戻す（ちびコレ 2026-11-09）
      const first = !("sel" in pane.dataset);
      pane.scrollTop = 0; pane.dataset.sel = String(sel);
      jump = !first && mobile();
    }
    const c = find(sel);
    if (c && !c.draft) { const box = el("div", "ds-empty"); box.append(spinner(), el("p", null, "下書きを作成しています")); pane.append(box); }
    else if (c) pane.append(editing && editing.id === c.id ? editView(c) : postView(c));
    else if (allDone) pane.append(el("div", "ds-empty", onlyDay && onlyDay !== today() ? "この日の候補は以上です" : "今日の候補は以上です"));
    const topEdge = mobile() ? parseFloat(getComputedStyle(document.querySelector(".split")).paddingTop) || 0 : 0; // スマートフォンは状態の帯の下が上端
    // 中身を入れた後に送る。送り先は詳細の頭でなくタブの行（タブを押したときにタブが画面の外に出ないように。2026-12-04 清水さん）
    const tabsEl = $("tabs");
    if (jump && tabsEl.getBoundingClientRect().top < topEdge) tabsEl.scrollIntoView({ block: "start" });
  }

  // 投稿済みの一覧の 1 行（押せない。X の投稿へのリンクだけが押せる）
  function postedRow(c) {
    const row = el("div", "li-row");
    const b = el("div", "li li-static");
    const top = el("span", "li-top");
    top.append(el("span", "li-ctx", ctxLabels(c).join("・"))); // 出た日時は右の札に出る
    const tags = stateTags(c); if (tags.length) { const box = el("span", "li-tags"); box.append(...tags); top.append(box); }
    const head = c.draft ? c.draft.text.split("\n")[0] : c.title;
    const h = el("span", "li-head", head); h.title = head;
    b.append(top, h);
    if (c.nums) b.append(numsLine(c.nums)); // X の投稿の下と同じく、アイコンと数字だけ（2026-12-03 清水さん「見本ok」）
    const xh = safeHref(c.external_link);
    if (xh) { const a = el("a", "ds-link x-link li-x", texts().x_link); a.href = safeHref(xh); a.target = "_blank"; a.rel = "noopener noreferrer"; b.append(a); }
    row.append(b);
    return row;
  }

  // 数字の項目（画面の名前・アイコン）。名前は X の分析画面の語に合わせる（2026-12-03 清水さんの校正）
  const NUM_LABEL = { impressions: "インプレッション", engagements: "エンゲージメント", likes: "いいね", reposts: "リポスト", replies: "返信",
    bookmarks: "ブックマーク", link_clicks: "リンクのクリック", profile_clicks: "プロフィールへのアクセス" };
  const NUM_ICON = { impressions: "M2 13V9M6 13V5M10 13V7M14 13V3", likes: "M8 13s-5-3-5-7a2.5 2.5 0 0 1 5-1 2.5 2.5 0 0 1 5 1c0 4-5 7-5 7z",
    reposts: "M4 6l2-2 2 2M6 4v7h5M12 10l-2 2-2-2M10 12V5H5", bookmarks: "M4 2h8v12l-4-3-4 3z",
    link_clicks: "M7 9a3 3 0 0 0 4 0l2-2a3 3 0 0 0-4-4l-1 1M9 7a3 3 0 0 0-4 0L3 9a3 3 0 0 0 4 4l1-1" };
  function numsLine(nums) {
    const line = el("span", "li-nums");
    for (const k of ["impressions", "likes", "reposts", "bookmarks", "link_clicks"]) {
      const n = el("span", "li-num"); n.title = NUM_LABEL[k]; n.setAttribute("aria-label", `${NUM_LABEL[k]} ${fmtNum(nums[k])}`);
      n.append(svgIcon(NUM_ICON[k], "num-icon"), document.createTextNode(fmtNum(nums[k]))); line.append(n);
    }
    return line;
  }

  // ── アナリティクス（メニューから全画面。2026-12-03 清水さん「見本ok」。形の正本は CONTRACT 7.2） ──
  // 材料は 90 日分を 1 回だけ取り、期間は手元で切り出す。画面を開いた後に裏で先に取っておき、開くときは手元の分をすぐ出して裏で取り直す
  // （スマートフォンから Mac までの往復が 0.7 秒かかり、取りに行くたびに数秒待たせていた。2026-12-03 16:28 清水さん）
  const dash = { days: 7, unit: "day", tab: "overview", sort: { key: "posted_at", dir: -1 }, d90: null, at: 0, inflight: null, data: null };
  const DASH_FRESH_MS = 5 * 60 * 1000;
  function fetchAnalytics() {
    if (dash.inflight) return dash.inflight;
    dash.inflight = api("/api/analytics?days=90").then((r) => {
      if (r.status !== 200) throw new Error(String(r.status));
      dash.d90 = r.js; dash.at = Date.now(); return r.js;
    }).finally(() => { dash.inflight = null; });
    return dash.inflight;
  }
  function prefetchAnalytics() { if (!dash.d90 && !dash.inflight) fetchAnalytics().catch(() => {}); }
  async function openAnalytics() {
    let root = $("dash");
    if (!root) { root = el("div", "dash"); root.id = "dash"; root.setAttribute("role", "dialog"); root.setAttribute("aria-label", "アナリティクス"); document.body.append(root); }
    root.hidden = false; document.body.classList.add("dash-open");
    if (dash.d90) { drawAnalytics(); if (Date.now() - dash.at > DASH_FRESH_MS) fetchAnalytics().then(() => { if (!root.hidden) drawAnalytics(); }).catch(() => {}); return; }
    await loadAnalytics();
  }
  function closeAnalytics() { const r = $("dash"); if (r) r.hidden = true; document.body.classList.remove("dash-open"); }
  async function loadAnalytics() {
    const root = $("dash"); root.replaceChildren(dashHead(), spinner());
    try { await fetchAnalytics(); }
    catch (_) { const box = el("div", "ds-empty"); box.append(el("p", null, LOAD_FAIL), btn("再読み込み", "ds-btn-secondary", loadAnalytics)); root.replaceChildren(dashHead(), box); return; }
    drawAnalytics();
  }
  function dashHead() {
    const h = el("header", "dash-head");
    const back = el("button", "ds-icon-btn"); back.type = "button"; back.setAttribute("aria-label", "戻る"); back.title = "戻る";
    back.append(svgIcon("M10 3L5 8l5 5")); back.addEventListener("click", closeAnalytics);
    h.append(back, el("h1", null, "アナリティクス"));
    const d = dash.data;
    if (d && d.last_ok_at) h.append(el("span", "dash-meta", "最終更新" + fmtSlot(fmtLocal(d.last_ok_at))));
    return h;
  }
  // UTC の ISO 8601 を、画面の日時の形（YYYY-MM-DDTHH:MM、日本時間）にする
  function fmtLocal(iso) {
    const t = new Date(iso); const j = new Date(t.getTime() + 9 * 3600 * 1000);
    return j.toISOString().slice(0, 16);
  }
  // 棒のグラフ 1 つ（見出し・棒・目盛り）。items の v は数（null は棒を出さない）。負の数は下向きの色で、高さは絶対値で比べる
  function chartBlock(title, tipText, items, cls) {
    const ch = el("div", "dash-chart-h"); ch.append(el("span", null, title));
    const tip = el("span", "dash-tip", "i"); tip.title = tipText; tip.setAttribute("aria-label", tipText); tip.tabIndex = 0; ch.append(tip);
    const hs = barHeights(items.map((x) => Math.abs(x.v || 0)));
    const bars = el("div", "dash-bars"), labs = el("div", "dash-xlab");
    const n = items.length, many = n > 7;
    bars.style.gap = labs.style.gap = n > 31 ? "1px" : "4px"; // 90 日は隙間を詰めて幅に収める
    const every = n <= 7 ? 1 : Math.ceil(n / 6); // 7 本までは毎回、それより多いと目盛りは 7 つまで（狭い幅でも重ならない）
    const md = (k) => (dash.unit === "month" ? `${Number(k.slice(5, 7))}月` : `${Number(k.slice(5, 7))}/${Number(k.slice(8))}`);
    items.forEach((x, i) => {
      const b = el("div", "dash-b" + (cls ? " " + cls : "") + (x.v < 0 ? " neg" : "")); b.style.height = x.v ? `max(2px, ${hs[i]}%)` : "0"; // 0 と null は棒を出さない
      b.title = `${md(x.key)} ${x.text}`;
      if (n <= 7 && x.v) b.append(el("span", null, x.text));
      bars.append(b);
      const last = i === n - 1, show = last || (i % every === 0 && n - 1 - i >= every / 2);
      // 7 本までは両端も棒の真下の中央（2026-12-03 清水さん「12/3 が右端に寄ってる」）。多いときだけ両端を内側へそろえる
      const lab = el("span", many && last ? "x-last" : many && i === 0 ? "x-first" : null);
      if (show) lab.append(el("b", null, md(x.key)));
      labs.append(lab);
    });
    return [ch, bars, labs];
  }
  function drawAnalytics() {
    const root = $("dash"), d = (dash.data = sliceAnalytics(dash.d90, dash.days));
    const body = el("div", "dash-body");
    if (!d.connected) {
      const box = el("div", "ds-empty dash-off"); box.append(el("p", null, "X と連携していません"), el("code", null, "x-curator-x-auth"), el("p", "dash-off-note", "を実行してください"));
      root.replaceChildren(dashHead(), box); return;
    }
    const bar = el("div", "dash-bar");
    const tabs = el("div", "ds-tabs"); tabs.setAttribute("role", "tablist");
    for (const [k, t] of [["overview", "概要"], ["posts", "投稿"]]) {
      const b = el("button", null, t); b.type = "button"; b.setAttribute("role", "tab"); b.setAttribute("aria-selected", String(dash.tab === k));
      b.addEventListener("click", () => { dash.tab = k; drawAnalytics(); }); tabs.append(b);
    }
    const seg = el("div", "ds-seg"); seg.setAttribute("role", "group"); seg.setAttribute("aria-label", "期間");
    for (const n of [7, 28, 90]) {
      const b = el("button", null, `${n} 日`); b.type = "button"; b.setAttribute("aria-pressed", String(dash.days === n));
      b.addEventListener("click", () => { if (dash.days !== n) { dash.days = n; drawAnalytics(); } }); seg.append(b);
    }
    bar.append(tabs, seg); body.append(bar);
    if (dash.tab === "overview") {
      // 棒の単位（日・週・月。2026-12-04 清水さん「週次/月次のビューを追加」）。期間とは別に選ぶ
      const bar2 = el("div", "dash-bar2"), useg = el("div", "ds-seg"); useg.setAttribute("role", "group"); useg.setAttribute("aria-label", "集計の単位");
      for (const [u, t] of [["day", "日"], ["week", "週"], ["month", "月"]]) {
        const b = el("button", null, t); b.type = "button"; b.setAttribute("aria-pressed", String(dash.unit === u));
        b.addEventListener("click", () => { if (dash.unit !== u) { dash.unit = u; drawAnalytics(); } }); useg.append(b);
      }
      bar2.append(useg); body.append(bar2);
      const stats = el("div", "dash-stats");
      // フォロワー：今の数と期間の中の増減（2026-12-04 清水さん「フォロワー数の増減を追加」）
      const fc = followerCard(d.followers), fcard = el("div", "ds-card ds-stat");
      fcard.append(el("span", "ds-stat-label", "フォロワー"), el("span", "ds-stat-value", fmtNum(fc.now)));
      if (fc.delta != null) fcard.append(el("span", "ds-stat-delta" + (fc.delta < 0 ? " neg" : ""), fmtDelta(fc.delta)));
      stats.append(fcard);
      for (const k of ["impressions", "engagements", "likes", "reposts", "replies", "bookmarks", "link_clicks", "profile_clicks"]) {
        const c = el("div", "ds-card ds-stat"); c.append(el("span", "ds-stat-label", NUM_LABEL[k]), el("span", "ds-stat-value", fmtNum(d.totals[k]))); stats.append(c);
      }
      body.append(stats);
      const series = unitSeries(d.by_day, d.followers, dash.unit);
      const head = { day: "投稿日ごとの", week: "週ごとの", month: "月ごとの" }[dash.unit];
      body.append(...chartBlock(`${head}インプレッション`,
        "その期間に出した投稿の、今のインプレッションの合計です。X の分析の「その日に付いたインプレッション」とは違います",
        series.map((x) => ({ key: x.key, v: x.impressions, text: fmtNum(x.impressions) })), ""));
      body.append(...chartBlock(`${head.replace("投稿日", "日")}フォロワーの増減`,
        "1 日 1 回取ったフォロワー数の、前の数との差です。取り始めた日より前は出ません",
        series.map((x) => ({ key: x.key, v: x.followers, text: x.followers == null ? "—" : fmtDelta(x.followers) })), "f"));
    } else {
      const cols = ["impressions", "likes", "reposts", "bookmarks", "link_clicks", "engagements"];
      // 並べ替え（2026-12-03 16:28 清水さん「インプレッションの降順/昇順で並び替えられるように」）。列の見出しでも並べ替えられる
      const sortBox = el("label", "dash-sortsel");
      const sel = el("select", "ds-select"); sel.setAttribute("aria-label", "並べ替え");
      for (const [v, t] of [["posted_at:-1", "新しい順"], ["impressions:-1", "インプレッションが多い順"], ["impressions:1", "インプレッションが少ない順"]]) {
        const o = el("option", null, t); o.value = v; sel.append(o);
      }
      const cur = `${dash.sort.key}:${dash.sort.dir}`; if ([...sel.options].some((o) => o.value === cur)) sel.value = cur; else { const o = el("option", null, "列の見出しの順"); o.value = cur; o.hidden = true; sel.append(o); sel.value = cur; }
      sel.addEventListener("change", () => { const [k, dir] = sel.value.split(":"); dash.sort = { key: k, dir: Number(dir) }; drawAnalytics(); });
      sortBox.append(sel); body.append(sortBox);
      const wrap = el("div", "dash-table-wrap"); const t = el("table", "dash-table");
      const tr = el("tr");
      for (const k of ["posted_at", ...cols]) {
        const th = el("th", null, k === "posted_at" ? "投稿" : NUM_LABEL[k]); th.scope = "col";
        if (dash.sort.key === k) th.setAttribute("aria-sort", dash.sort.dir < 0 ? "descending" : "ascending");
        const b = el("button", "dash-sort", th.textContent + (dash.sort.key === k ? (dash.sort.dir < 0 ? " ▼" : " ▲") : "")); b.type = "button";
        b.addEventListener("click", () => { dash.sort = { key: k, dir: dash.sort.key === k ? -dash.sort.dir : -1 }; drawAnalytics(); });
        th.replaceChildren(b); tr.append(th);
      }
      const thead = el("thead"); thead.append(tr); t.append(thead);
      const tb = el("tbody");
      for (const p of sortPosts(d.posts, dash.sort.key, dash.sort.dir)) {
        const r = el("tr"); const first = el("td");
        const href = safeHref(p.url);
        const a = el(href ? "a" : "span", "dash-head-link", p.head || ""); // 下線は付けない（2026-12-03 清水さん）。外へのアイコンで X の投稿が開くことを示す
        if (href) { a.href = safeHref(href); a.target = "_blank"; a.rel = "noopener noreferrer"; a.title = texts().x_link; a.append(svgIcon("M6 3h7v7M13 3L5.5 10.5M11 9.5V13H3V5h3.5", "ext-icon")); }
        first.append(el("span", "dash-when", fmtSlot(p.posted_at)), a); r.append(first);
        for (const k of cols) r.append(el("td", null, fmtNum(p[k])));
        tb.append(r);
      }
      if (!d.posts.length) { const r = el("tr"); const td = el("td", "ds-empty", "この期間の投稿はありません"); td.colSpan = cols.length + 1; r.append(td); tb.append(r); }
      t.append(tb); wrap.append(t); body.append(wrap);
    }
    root.replaceChildren(dashHead(), body);
  }

  // 「投稿を止める」（SPEC_stage3 3.7）。確認の面の後に止める印を書き、サーバーが排他を取れれば Buffer の予約を取り下げる
  async function pauseNow() {
    if (!(await ask(texts().pause_q, texts().pause_ok, texts().pause_note))) return;
    await post("/api/send/pause", {}, null, "pause"); await load();
  }

  // ── 通知（Web Push。SPEC_notify）。iPhone はホーム画面に追加したアプリの中で、押したときにだけ許可を求められる ──
  const pushSupported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  let pushOn = false;
  async function pushState() {
    if (!pushSupported()) return;
    try {
      const reg = await navigator.serviceWorker.getRegistration("/");
      const sub = reg ? await reg.pushManager.getSubscription() : null;
      pushOn = Boolean(sub) && Notification.permission === "granted";
    } catch (_) { pushOn = false; }
  }
  const b64uBytes = (s) => { const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (s.length % 4)) % 4)); return Uint8Array.from(b, (c) => c.charCodeAt(0)); };
  async function togglePush() {
    const fail = (msg) => toast(msg, { kind: "error" });
    try {
      if (pushOn) {
        const reg = await navigator.serviceWorker.getRegistration("/");
        const sub = reg ? await reg.pushManager.getSubscription() : null;
        if (sub) { await api("/api/push/unsubscribe", { endpoint: sub.endpoint }); await sub.unsubscribe(); }
        pushOn = false; toast("通知をオフにしました"); return;
      }
      // 許可を求めるのは押した直後に（iPhone は押した操作の中でしか許可の面を出さない）
      const perm = await Notification.requestPermission();
      if (perm !== "granted") return fail("通知が許可されていません。iPhone の設定の「通知」で x-curator を許可してください");
      const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
      await navigator.serviceWorker.ready;
      const k = await api("/api/push/key");
      if (k.status !== 200 || !k.js || !k.js.key) return fail("通知をオンにできませんでした");
      const sub = (await reg.pushManager.getSubscription()) || (await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uBytes(k.js.key) }));
      const r = await api("/api/push/subscribe", sub.toJSON());
      if (r.status !== 200) return fail("通知をオンにできませんでした");
      pushOn = true; toast("通知をオンにしました");
    } catch (_) { fail("通知をオンにできませんでした"); }
  }

  // 右上のメニュー（アイコンのボタン。開いた面は周りを押し下げず上に重ね、項目を選んだらその場で閉じる）
  function menuBox() {
    const box = el("div", "menu-wrap");
    const b = el("button", "ds-icon-btn"); b.type = "button"; b.id = "menu-btn";
    b.setAttribute("aria-label", "メニュー"); b.title = "メニュー"; b.setAttribute("aria-haspopup", "menu"); b.setAttribute("aria-expanded", "false");
    b.append(svgIcon("M3 4h10M3 8h10M3 12h10", "menu-icon"));
    let menu = null;
    const close = () => { if (menu) { menu.remove(); menu = null; b.setAttribute("aria-expanded", "false"); document.removeEventListener("click", outside, true); document.removeEventListener("keydown", esc); } };
    const outside = (e) => { if (menu && !box.contains(e.target)) close(); };
    const esc = (e) => { if (e.key === "Escape") { close(); b.focus(); } };
    const item = (label, fn, badge = "") => {
      const li = el("li", null, label); li.setAttribute("role", "menuitem"); li.tabIndex = 0;
      if (badge) li.append(el("span", "menu-badge", badge));
      const go = () => { close(); fn(); }; li.addEventListener("click", go); li.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } }); return li;
    };
    const actionItem = (label, fn) => {
      const li = el("li", "menu-action"); li.setAttribute("role", "none");
      const act = btn(label, "ds-btn-primary menu-add-btn", () => { close(); fn(); });
      li.append(act); return li;
    };
    b.addEventListener("click", () => {
      if (menu) { close(); return; }
      menu = el("ul", "ds-menu menu-pop"); menu.setAttribute("role", "menu"); menu.setAttribute("aria-label", "メニュー");
      for (const k of menuItems(data && data.send, pushSupported())) {
        if (k === "add") menu.append(actionItem("URLを追加", openAddUrl));
        else if (k === "profile") menu.append(item("プロフィール", openProfile));
        else if (k === "sources") menu.append(item("Webサイト", openSources));
        else if (k === "notify") menu.append(item("通知", togglePush, pushOn ? "ON" : ""));
        else if (k === "analytics") menu.append(item("アナリティクス", openAnalytics));
        else if (k === "harness") menu.append(item("ハーネス", openHarness));
        else if (k === "pause") menu.append(item(texts().pause, pauseNow));
      }
      box.append(menu); b.setAttribute("aria-expanded", "true");
      document.addEventListener("click", outside, true); document.addEventListener("keydown", esc);
      const first = menu.querySelector("[role=menuitem]"); if (first) first.focus();
    });
    box.append(b);
    return box;
  }

  // 「URL を追加」の面。記事の URL を渡すと、毎朝の候補と同じ形で下書きを作る（11:19 の機能。入口をメニューへ移した）
  function openAddUrl() {
    const d = el("dialog", "ds-dialog add-dlg"); d.setAttribute("aria-label", "URLを追加");
    const form = addUrlRow(() => d.close());
    const no = btn("キャンセル", "ds-btn-quiet", () => d.close());
    const acts = el("div", "ds-row dialog-acts"); acts.append(no);
    d.append(form, acts); document.body.append(d);
    d.addEventListener("close", () => d.remove());
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
    d.showModal(); const i = form.querySelector("input"); if (i) i.focus();
  }

  // 巡回サイトの追加（即時 RSS/Atom 検証）と登録済みサイト一覧（SPEC_oss 2.4）
  function openSources() {
    const d = el("dialog", "ds-dialog add-dlg"); d.setAttribute("aria-label", "Webサイト");
    const h = el("h2", null, "Webサイト");
    const form = el("form", "add-row");
    const f = el("label", "ds-field"); const inp = el("input", "ds-input"); inp.type = "url"; inp.inputMode = "url"; inp.required = true; inp.placeholder = "https://example.com";
    const hit = el("span", "ds-input-hit"); hit.append(inp); f.append(el("span", "ds-label", "Web サイト / RSS の URL"), hit);
    const go = btn("追加", "ds-btn-primary", () => {}); go.type = "submit";
    form.append(f, go);
    const errBox = el("p", "ds-field-error"); errBox.hidden = true;
    const listBox = el("div", "sources-list");
    const renderList = async () => {
      listBox.replaceChildren(el("p", null, "読み込み中..."));
      const r = await api("/api/sources");
      if (r.status !== 200 || !r.js) { listBox.replaceChildren(el("p", "ds-field-error", "一覧を読み込めませんでした")); return; }
      const rows = r.js.sources || [];
      if (!rows.length) { listBox.replaceChildren(el("p", null, "登録済みのサイトはまだありません")); return; }
      const ul = el("ul", "ds-list");
      for (const s of rows) {
        const li = el("li", "source-row");
        const meta = el("div", "source-meta");
        meta.append(el("strong", null, s.name), el("div", "source-url", s.feed_url));
        const st = s.last_status === "error" ? "エラー: " + (s.last_error || "取得失敗")
          : s.last_status === "ok" ? "最終取得: " + (s.last_count ?? 0) + " 件" : "未取得";
        meta.append(el("div", "source-status", st));
        const ops = el("div", "ds-row");
        ops.append(btn(s.enabled ? "有効" : "停止中", s.enabled ? "ds-btn-secondary" : "ds-btn-quiet", async () => {
          await api("/api/sources/toggle", { id: s.id, enabled: !s.enabled }); await renderList();
        }));
        ops.append(btn("削除", "ds-btn-quiet", async () => {
          await api("/api/sources/remove", { id: s.id }); await renderList();
        }));
        li.append(meta, ops); ul.append(li);
      }
      listBox.replaceChildren(ul);
    };
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const url = inp.value.trim(); if (!url) return;
      errBox.hidden = true; go.disabled = true; go.textContent = "確認中...";
      try {
        const r = await api("/api/sources", { url });
        if (r.status === 201 || r.status === 200) {
          inp.value = ""; toast("サイトを追加しました"); await renderList();
        } else {
          errBox.textContent = (r.js && r.js.reason) || "サイトを追加できませんでした";
          errBox.hidden = false;
        }
      } finally { go.disabled = false; go.textContent = "追加"; }
    });
    const acts = el("div", "ds-row dialog-acts"); acts.append(btn("閉じる", "ds-btn-quiet", () => d.close()));
    d.append(h, form, errBox, listBox, acts); document.body.append(d);
    d.addEventListener("close", () => d.remove());
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
    d.showModal(); renderList(); inp.focus();
  }

  // プロフィール・文体設定（SPEC_oss 3.1）
  function openProfile() {
    const d = el("dialog", "ds-dialog add-dlg"); d.setAttribute("aria-label", "プロフィール");
    const h = el("h2", null, "プロフィール");
    const form = el("form", "profile-form");
    const mk = (label, tag = "input") => {
      const f = el("label", "ds-field"); const i = el(tag, "ds-input");
      f.append(el("span", "ds-label", label), i); return { f, i };
    };
    const fName = mk("表示名"); const fHandle = mk("X ハンドル（例: @curator）");
    const fTopics = mk("関心トピック（カンマ区切り）"); const fTone = mk("下書きの文体ルール", "textarea");
    const errBox = el("p", "ds-field-error"); errBox.hidden = true;
    const saveBtn = btn("保存", "ds-btn-primary", () => {}); saveBtn.type = "submit";
    const acts = el("div", "ds-row dialog-acts"); acts.append(btn("キャンセル", "ds-btn-quiet", () => d.close()), saveBtn);
    form.append(fName.f, fHandle.f, fTopics.f, fTone.f, errBox, acts);
    api("/api/profile").then((r) => {
      if (r.status !== 200 || !r.js) return;
      fName.i.value = r.js.author_name || ""; fHandle.i.value = r.js.handle || "";
      fTopics.i.value = (r.js.topics || []).join(", "); fTone.i.value = (r.js.draft_style && r.js.draft_style.tone) || "";
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault(); errBox.hidden = true; saveBtn.disabled = true;
      try {
        const topics = fTopics.i.value.split(/[,、]/).map((s) => s.trim()).filter(Boolean);
        const r = await api("/api/profile", {
          author_name: fName.i.value.trim(), handle: fHandle.i.value.trim(),
          topics, draft_style: { tone: fTone.i.value.trim() },
        });
        if (r.status === 200 && r.js) {
          ME = { name: r.js.author_name, handle: r.js.handle };
          d.close(); toast("プロフィールを保存しました"); render();
        } else { errBox.textContent = (r.js && r.js.reason) || "保存できませんでした"; errBox.hidden = false; }
      } finally { saveBtn.disabled = false; }
    });
    d.append(h, form); document.body.append(d);
    d.addEventListener("close", () => d.remove());
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
    d.showModal();
  }

  // 自動改善ハーネス（提案の承認/見送り・版管理・ロールバック・答え合わせ評価。SPEC_feedback_4b・R-OSS-8）
  function openHarness() {
    const d = el("dialog", "ds-dialog add-dlg"); d.setAttribute("aria-label", "ハーネス");
    const h = el("h2", null, "ハーネス");
    const body = el("div", "harness-body");
    const fmtPct = (v) => v == null ? "—" : Math.round(v * 100) + "%";
    const renderHarness = async () => {
      body.replaceChildren(el("p", null, "読み込み中..."));
      const r = await api("/api/harness");
      if (r.status !== 200 || !r.js) { body.replaceChildren(el("p", "ds-field-error", "ハーネス情報を読み込めませんでした")); return; }
      const j = r.js;
      const frag = document.createDocumentFragment();
      frag.append(el("p", null, "現在のルール版: v" + j.active_version.version + "（" + (j.active_version.note || "初期版") + "）"));
      if (j.evaluation) {
        const b = j.evaluation.before, a = j.evaluation.after;
        const ev = el("div", "harness-eval");
        ev.append(
          el("strong", null, "答え合わせ評価（改訂前 → 改訂後）"),
          el("div", null, "採用率: " + fmtPct(b.adoption_rate) + " → " + fmtPct(a.adoption_rate)),
          el("div", null, "編集率: " + fmtPct(b.edit_rate) + " → " + fmtPct(a.edit_rate)),
          el("div", null, "1日後インプレッション中央値: " + (b.median_impressions_1d ?? "—") + " → " + (a.median_impressions_1d ?? "—")),
        );
        frag.append(ev);
      }
      frag.append(el("h3", null, "改善提案"));
      const suggs = j.suggestions || [];
      if (!suggs.length) {
        frag.append(el("p", null, "未確認の改善提案はありません"));
      } else {
        for (const s of suggs) {
          const card = el("div", "harness-card");
          const tag = s.is_candidate_trend ? "傾向の候補" : ("確度: " + s.confidence);
          card.append(
            el("div", null, "当てた理由（推定）: " + s.inferred_reason),
            el("div", null, "対象: " + s.where + " / 根拠: " + (s.evidence_ids || []).length + " 件 / " + tag),
            el("div", null, "- " + s.proposed_before),
            el("div", null, "+ " + s.proposed_after),
          );
          const ops = el("div", "ds-row");
          ops.append(
            btn("承認して適用", "ds-btn-primary", async () => {
              const res = await api("/api/harness/approve", { id: s.id });
              if (res.status === 200) { toast("新バージョンを適用しました"); await renderHarness(); }
              else fail((res.js && res.js.reason) || "適用できませんでした", false);
            }),
            btn("見送り", "ds-btn-quiet", async () => {
              await api("/api/harness/dismiss", { id: s.id }); await renderHarness();
            }),
          );
          card.append(ops); frag.append(card);
        }
      }
      frag.append(el("h3", null, "バージョン履歴"));
      const ul = el("ul", "ds-list");
      for (const v of j.versions || []) {
        const li = el("li", "source-row");
        li.append(el("span", null, "v" + v.version + (v.active ? "（適用中）" : "") + " " + (v.note || "")));
        if (!v.active) {
          li.append(btn("この版に戻す", "ds-btn-secondary", async () => {
            const res = await api("/api/harness/rollback", { version: v.version });
            if (res.status === 200) { toast("v" + v.version + " に戻しました"); await renderHarness(); }
          }));
        }
        ul.append(li);
      }
      frag.append(ul);
      body.replaceChildren(frag);
    };
    const acts = el("div", "ds-row dialog-acts"); acts.append(btn("閉じる", "ds-btn-quiet", () => d.close()));
    d.append(h, body, acts); document.body.append(d);
    d.addEventListener("close", () => d.remove());
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
    d.showModal(); renderHarness();
  }

  // 照合の面（SPEC_stage3 3.6）。選択肢の前に、関係する Buffer の投稿と、前後 48 時間のほかの Buffer の予約を出す
  function resolvePanel(c) {
    const box = el("section", "resolve"); box.setAttribute("aria-busy", "true");
    const got = resolveCache.get(c.handoff_id);
    if (!got) {
      box.append(spinner());
      resolveCache.set(c.handoff_id, { pending: true });
      api("/api/handoff?id=" + c.handoff_id).then((r) => {
        resolveCache.set(c.handoff_id, r.status === 200 ? { js: r.js } : { err: (r.js && r.js.reason) || LOAD_FAIL });
      }).catch(() => resolveCache.set(c.handoff_id, { err: LOAD_FAIL })).finally(render);
      return box;
    }
    if (got.pending) { box.append(spinner()); return box; }
    box.removeAttribute("aria-busy");
    if (got.err) {
      box.append(el("p", "ds-field-error", got.err), btn("再読み込み", "ds-btn-secondary", () => { resolveCache.delete(c.handoff_id); render(); }));
      return box;
    }
    const T = texts(), j = got.js, st = (s) => T.buffer_status[s] || s;
    const table = (rows, cols) => {
      const w = el("div", "ds-table-wrap"), t = el("table", "ds-table"), hd = el("tr"), tb = el("tbody");
      for (const k of cols) hd.append(el("th", null, T.cols[k]));
      const th = el("thead"); th.append(hd); t.append(th, tb);
      for (const r of rows) {
        const tr = el("tr");
        for (const k of cols) {
          const td = el("td", k === "head" ? "td-head" : null);
          if (k === "status") td.append(el("span", r.status === "sent" ? "ds-tag ds-tag-success" : "ds-tag", st(r.status)));
          else if (k === "due") td.textContent = fmtDue(r.dueAt);
          else if (k === "link") { const h = safeHref(r.externalLink); if (h) { const a = el("a", "ds-link", T.x_link); a.href = safeHref(h); a.target = "_blank"; a.rel = "noopener noreferrer"; td.append(a); } else td.textContent = "―"; }
          else td.textContent = r.head;
          tr.append(td);
        }
        tb.append(tr);
      }
      w.append(t); return w;
    };
    box.append(el("h3", "resolve-h", T.related), table(j.related, ["status", "due", "link"]));
    if (j.foreign.length) box.append(el("h3", "resolve-h", T.foreign), table(j.foreign, ["status", "due", "head"]));
    const uf = el("label", "ds-field resolve-url"); const ui = el("input", "ds-input"); ui.type = "url"; ui.inputMode = "url";
    const uh = el("span", "ds-input-hit"); uh.append(ui); uf.append(el("span", "ds-label", T.url_label), uh); box.append(uf);
    const bar = el("div", "ds-row resolve-bar"); bar.setAttribute("role", "group");
    Object.entries(T.choices).forEach(([key, label], i) => {
      bar.append(busyBtn(btn(label, i === 0 ? "ds-btn-primary" : "ds-btn-secondary", async () => {
        if (await post("/api/handoff/resolve", resolveBody(c.handoff_id, key, ui.value), null, "resolve:" + key)) { resolveCache.clear(); await load(); }
        else { resolveCache.delete(c.handoff_id); render(); }
      }), "resolve:" + key));
    });
    box.append(bar);
    return box;
  }

  // 記事の URL を渡して、今日の候補に足す（2026-12-03 清水さん）。下書きはサーバーが別のプロセスで作り、できるまで「作成中」で出る
  let pollTimer = null;
  function addUrlRow(onDone) {
    const row = el("form", "add-row");
    const f = el("label", "ds-field"); const i = el("input", "ds-input"); i.type = "url"; i.inputMode = "url"; i.required = true;
    const hit = el("span", "ds-input-hit"); hit.append(i); f.append(el("span", "ds-label", "記事の URL"), hit);
    const go = busyBtn(btn("追加", "ds-btn-primary", () => {}), "add-url"); go.type = "submit";
    row.append(f, go);
    row.addEventListener("submit", async (e) => {
      e.preventDefault();
      const url = i.value.trim(); if (!url || busy) return;
      const r = await post("/api/add_url", { url }, (reason, cid) => {
        const found = cid && find(cid);
        if (found) { // 同じ記事がもう候補にあれば、その候補を開く
          tab = data.candidates.some((c) => c.id === cid) ? "cand" : data.adopted.some((c) => c.id === cid) ? "adopted" : data.scheduled.some((c) => c.id === cid) ? "sched" : "posted";
          sel = cid; editing = null;
        }
        if (onDone) onDone();
        fail(reason, false);
      }, "add-url");
      if (r && onDone) onDone();
      if (r) { i.value = ""; onlyDay = null; tab = "cand"; sel = r.candidate_id; editing = null; await load(); toast("下書きを作成しています"); }
      else render();
    });
    return row;
  }

  // 登録していないスマートフォン（SPEC 3.6.1）: 申し込み → Mac の画面で同じ番号を許可 → 開く
  function pairView() {
    const box = el("div", "pair");
    const go = btn("このスマートフォンを登録", "ds-btn-primary", async () => {
      go.disabled = true;
      let r; try { r = await api("/api/pair/request", {}); } catch (_) { r = { status: 0 }; }
      if (r.status !== 200) { msg.textContent = "登録を開始できませんでした。もう一度お試しください。"; go.disabled = false; return; }
      code.textContent = r.js.code; msg.textContent = "Macのx-curatorの画面で、この番号の「許可」を押してください"; go.hidden = true;
      const tick = async () => {
        let p = null; try { p = await api("/api/pair/poll", {}); } catch (_) { /* 一時的な失敗は待ち続ける */ }
        const st = p && p.js && p.js.status;
        if (st === "ok") return location.reload(); // 登録の画面で本体の DOM を差し替えたので、読み込み直して一覧を組み直す
        if (st !== "expired") return setTimeout(tick, 2000); // 通信の一時的な失敗では待ち続け、時間切れはサーバーが決める
        msg.textContent = "時間切れです。もう一度登録してください。"; code.textContent = ""; go.hidden = false; go.disabled = false;
      };
      setTimeout(tick, 2000);
    });
    const code = el("div", "pair-code"); const msg = el("p", "pair-msg");
    box.append(el("h1", "pair-title", "x-curator"), code, msg, go);
    document.body.replaceChildren(box);
  }

  function tabBtn(key, label) {
    const b = el("button", null, label); b.type = "button"; b.setAttribute("role", "tab"); b.setAttribute("aria-selected", String(tab === key)); // 中身が替わるのでタブ（U43）
    b.addEventListener("click", async () => { if (tab !== key && (await confirmLeave())) { tab = key; editing = null; render(); } });
    return b;
  }

  // 表示用の X アカウント情報（/api/day の profile から動的に反映）
  let ME = { name: "Curator", handle: "@curator" };

  function postRow(last, child) {
    const row = el("div", "row" + (last ? " last" : ""));
    const av = el("img", "av"); av.src = "/static/avatar.jpg"; av.alt = ""; av.width = 40; av.height = 40;
    const rail = el("div", "rail"); rail.append(av); row.append(rail);
    const who = el("div", "who"); who.append(el("span", "name", ME.name), el("span", "handle", ME.handle));
    const main = el("div", "row-main"); main.append(who, child); row.append(main);
    return row;
  }

  function marked(c) {
    const box = el("div", "text");
    const ck = c.draft.checks;
    const marks = [...ck.red_numbers.map((n) => ({ ...n, cls: "red", tip: "本文に無い数字" })), ...ck.derived.map((n) => ({ ...n, cls: "der", tip: "換算した数字" }))];
    for (const s of segments(c.draft.text, marks)) {
      if (!s.cls) { box.append(document.createTextNode(s.text)); continue; }
      const m = el("mark", s.cls, s.text); m.title = s.tip; box.append(m);
    }
    return box;
  }

  function reply(c) {
    const box = el("div");
    const href = safeHref(c.draft.reply);
    const a = el(href ? "a" : "span", "reply-url", c.draft.reply);
    if (href) { a.href = safeHref(href); a.target = "_blank"; a.rel = "noopener noreferrer"; a.append(svgIcon("M6 3h7v7M13 3L5.5 10.5M11 9.5V13H3V5h3.5", "ext-icon")); }
    box.append(a);
    const card = el("div", "card-link");
    let host = ""; try { host = href ? new URL(href).host : ""; } catch (_) { host = ""; }
    card.append(el("span", "card-host", host), el("span", "card-title", c.title));
    box.append(card);
    return box;
  }

  function checkTags(ck) {
    const out = [];
    const nRed = ck.red_numbers.length, nDer = ck.derived.length;
    if (ck.too_long) out.push("700字を超えています");
    if (ck.quotes.red) out.push("引用が長い");
    if (ck.url_in_text) out.push("本文にURL");
    if (!ck.reply_ok) out.push("返信がURLでない");
    const tags = out.map((t) => el("span", "ds-tag ds-tag-danger", t));
    // 数字の印の意味を画面に書く（U35。title の補足は指では読めない）
    if (nRed) tags.push(el("span", "ds-tag ds-tag-danger", `本文に無い数字${nRed}`));
    if (nDer) tags.push(el("span", "ds-tag ds-tag-warning", `換算した数字${nDer}`));
    return tags;
  }

  // 詳細の上の行: 日付・分野（灰色の地の札）・引用元（枠線だけの札）
  function ctxLine(c) {
    const line = el("div", "ctx");
    const labels = ctxLabels(c), nArea = c.area === "指定" ? 0 : 1;
    line.append(el("span", "ctx-day", `${Number(c.day.slice(5, 7))}/${Number(c.day.slice(8))}`),
      ...labels.map((t, i) => el("span", i < nArea ? "ds-tag" : "ds-tag src-tag", t)));
    if (c.state === "却下") line.append(el("span", "ds-tag ds-tag-danger", "却下")); // 薄さだけでなく語でも状態を出す
    return line;
  }

  function postView(c) {
    const art = el("article", "post" + (c.state === "却下" ? " post-rejected" : ""));
    art.append(ctxLine(c));
    art.append(postRow(false, marked(c)), postRow(true, reply(c)));
    const n = count(c.draft.text);
    // 上の行：左に札（予約の日時・編集済み・検査）、右に文字数。下の行：操作（2026-12-03 清水さん「文字数は右寄せ、左にラベル」）
    const meta = el("div", "bar-meta");
    const left = el("span", "bar-left");
    const when = c.state === "予約済み" ? `${fs(c.scheduled_at)}に投稿` : c.state === "投稿済み" ? `${fs(c.scheduled_at)}に投稿した扱い` : "";
    if (when) left.append(el("span", "count when", when));
    if (c.edited) left.append(el("span", "ds-tag", "編集済み"));
    left.append(...checkTags(c.draft.checks));
    meta.append(left, el("span", "count" + (n > MAX ? " over" : ""), `${n} / ${MAX}`));
    const bar = el("div", "bar");
    const acts = el("div", "ds-row");
    const dec = (action) => () => decide(c, action, action === "adopt" || action === "reject");
    const full = showActButtons(tab, mobile());
    if (canPostNow(c, data.send)) { const b = btn(texts().post_now, "ds-btn-quiet", () => postNow(c)); b.dataset.act = "post_now"; acts.append(b); }
    if (c.edited && can(c, "edit")) { const b = btn("下書きを元に戻す", "ds-btn-quiet", () => revertDraft(c)); b.dataset.act = "revert"; acts.append(b); }
    if (can(c, "unschedule")) { const b = btn("予約を取り消す", "ds-btn-quiet", dec("unschedule")); b.dataset.act = "unschedule"; acts.append(b); }
    if (can(c, "undo")) { const b = btn("元に戻す", "ds-btn-quiet", dec("undo")); b.dataset.act = "undo"; acts.append(b); }
    if (full && can(c, "reject")) { const b = btn("却下", "ds-btn-quiet", dec("reject")); b.dataset.act = "reject"; acts.append(b); }
    if (full && can(c, "edit")) acts.append(btn("下書きを編集", "ds-btn-secondary", () => { editing = { id: c.id, dirty: () => false }; render(); }));
    if (can(c, "adopt")) { const b = btn("採用", "ds-btn-primary", dec("adopt")); b.dataset.act = "adopt"; acts.append(b); }
    if (full && tab === "adopted" && swipeActions(c, tab).right === "schedule") { const b = btn("予約", "ds-btn-primary", () => scheduleNow(c)); b.dataset.act = "schedule"; acts.append(b); }
    for (const b of acts.querySelectorAll("button")) busyBtn(b, `${b.dataset.act}:${c.id}`);
    const xh = safeHref(c.external_link);
    if (xh) { const a = el("a", "ds-link x-link", texts().x_link); a.href = safeHref(xh); a.target = "_blank"; a.rel = "noopener noreferrer"; left.append(a); }
    art.append(meta);
    if (acts.childElementCount) { bar.append(acts); art.append(bar); }
    if (canResolve(c)) art.append(resolvePanel(c));
    if (mobile()) swipeable(art, c);
    return art;
  }

  // 採用済みの候補を既定の枠（15 分より後の、空いている最初の枠）へ予約する。知らせの「元に戻す」で予約を取り消し、
  // 採用済みのタブでその投稿を開いた表示に戻す（2026-12-02・03 清水さん）
  async function scheduleNow(c) {
    if (busy || !c.default_slot) return;
    const slot = c.default_slot;
    if (tab === "adopted") sel = nextIn(data.adopted.map((x) => x.id), c.id); // 処理したら次の投稿へ（2026-12-03 清水さん）
    if (!(await post("/api/schedule", { candidate_id: c.id, base_version: c.draft.version, text: c.draft.text, reply: c.draft.reply, scheduled_at: slot, number_fix: 0 }, null, `schedule:${c.id}`))) { sel = c.id; render(); return; }
    await load();
    toast(`${fs(slot)}に予約しました`, { action: { label: "元に戻す", fn: async () => {
      if (busy) return;
      const now = find(c.id);
      if (now && can(now, "unschedule") && (await post("/api/decide", { candidate_id: now.id, draft_version: now.draft.version, action: "unschedule" }))) {
        if (!(await confirmLeave())) return;
        tab = "adopted"; sel = now.id; editing = null;
      }
      await load();
      const row = [...document.querySelectorAll("#list .li")].find((b) => b.getAttribute("aria-current") === "true");
      if (row) row.scrollIntoView({ block: "nearest" }); // 一覧でもその投稿の位置に戻す
    } } });
  }

  // 下書きを元に戻す（2026-12-03 清水さん）。最初の下書き（AI の版）と同じ中身で新しい版を保存する（版の履歴は残る）
  async function revertDraft(c) {
    if (busy || !c.original) return;
    if (!(await ask("下書きを元に戻しますか？", "元に戻す"))) return;
    if (!(await post("/api/draft", { candidate_id: c.id, base_version: c.draft.version, text: c.original.text, reply: c.original.reply, note: "下書きを元に戻す", number_fix: 0 }, null, `revert:${c.id}`))) return;
    await load();
    toast("下書きを元に戻しました");
  }

  // 今すぐ投稿（2026-12-03 清水さん）。確認の面の後に、今から 2 分後の予約として Buffer へその場で渡す。
  // 処理したら同じタブの次の投稿へ移る（取り消せない外への投稿なので「元に戻す」は出さない）
  async function postNow(c) {
    if (busy) return;
    if (!(await ask(texts().post_now_q, texts().post_now_ok, null, "ds-btn-primary"))) return;
    const list = tab === "cand" ? data.candidates : tab === "adopted" ? data.adopted : tab === "scheduled" ? data.scheduled : [];
    const back = sel;
    sel = nextIn(list.map((x) => x.id), c.id);
    if (!(await post("/api/post_now", { candidate_id: c.id, base_version: c.draft.version }, null, `post_now:${c.id}`))) { sel = back; await load(); return; }
    await load();
    toast(texts().post_now_done);
  }

  // 採用・却下の後に移る先: 候補の並びで今より後ろの未確認、無ければ前の未確認（無ければ null）
  function nextOpen(c) {
    const list = data.candidates, i = list.findIndex((x) => x.id === c.id);
    const open = (x) => x.id !== c.id && x.state === "未確認";
    const n = list.slice(i + 1).find(open) || list.slice(0, Math.max(i, 0)).find(open);
    return n ? n.id : null;
  }

  const DONE = { adopt: "採用しました", reject: "却下しました", unschedule: "予約を取り消しました", undo: "元に戻しました" };
  async function decide(c, action, withUndo) {
    if (busy) return; // 送っている間に押しても選択を動かさない
    const moves = tab === "cand" && (action === "adopt" || action === "reject");
    if (moves) sel = nextOpen(c);
    else if (tab === "adopted" && action === "reject") sel = nextIn(data.adopted.map((x) => x.id), c.id); // 採用済みも次の投稿へ // 返事を待つ間の再描画で処理済みの候補を描き戻さないよう先に移る（無ければ「以上です」）
    if (!(await post("/api/decide", { candidate_id: c.id, draft_version: c.draft.version, action }, null, `${action}:${c.id}`))) { if (moves || tab === "adopted") sel = c.id; render(); return; }
    await load();
    if (!withUndo) { toast(DONE[action]); return; }
    const fromAdopted = c.state === "採用済み";
    toast(DONE[action], { action: { label: "元に戻す", fn: async () => {
      if (busy) return;
      const now = find(c.id);
      if (now && can(now, "undo") && (await post("/api/decide", { candidate_id: now.id, draft_version: now.draft.version, action: "undo" }))) {
        if (fromAdopted) { await post("/api/decide", { candidate_id: now.id, draft_version: now.draft.version, action: "adopt" }); sel = now.id; tab = "adopted"; } // 採用済みから却下したものは採用済みに戻す
        else { sel = now.id; tab = "cand"; }
      }
      await load();
    } } });
  }

  // 画面の下の知らせ（DS の showToast と同じ約束）。成功は 3.75 秒（清水さんの指定）で消え、指やマウスを重ねている間とフォーカスの間は止める。
  // 失敗（kind: "error"）は role="alert" で、閉じる（✕）か操作を押すまで残る。閉じたら操作のボタンを外し、見えない札が押されないようにする
  let toastEl = null, toastTimer = null;
  function closeToast() {
    if (!toastEl) return;
    clearTimeout(toastTimer); toastEl.dataset.open = "false";
    for (const b of toastEl.querySelectorAll("button")) b.remove();
  }
  function toast(text, opts = {}) {
    const err = opts.kind === "error";
    if (toastEl && (toastEl.dataset.kind === "error") !== err) { closeToast(); toastEl.remove(); toastEl = null; } // 種類が変わるときは作り直す
    if (!toastEl) {
      const t = el("div", "ds-toast"); t.setAttribute("role", err ? "alert" : "status"); if (err) t.dataset.kind = "error";
      const arm = () => { clearTimeout(toastTimer); if (t.dataset.kind !== "error" && t.dataset.open === "true") toastTimer = setTimeout(closeToast, TOAST_MS); };
      t.addEventListener("pointerenter", () => clearTimeout(toastTimer)); t.addEventListener("pointerleave", arm);
      t.addEventListener("focusin", () => clearTimeout(toastTimer)); t.addEventListener("focusout", () => setTimeout(arm, 0));
      t.arm = arm; document.body.append(t); toastEl = t;
    }
    const t = toastEl;
    if (err) { const body = el("span", "ds-toast-text"); body.append(el("span", "ds-toast-msg", text)); t.replaceChildren(body); }
    else t.replaceChildren(document.createTextNode(text));
    if (opts.action) { const b = el("button", "ds-toast-action", opts.action.label); b.type = "button"; b.addEventListener("click", () => { closeToast(); opts.action.fn(); }); t.append(b); }
    if (err) { const x = el("button", "ds-icon-btn ds-toast-close"); x.type = "button"; x.setAttribute("aria-label", "閉じる"); x.append(svgIcon("M4 4l8 8M12 4l-8 8")); x.addEventListener("click", closeToast); t.append(x); }
    requestAnimationFrame(() => { t.dataset.open = "true"; t.arm(); });
  }

  // スマートフォンの幅では、右へスワイプで採用・左で却下・長押しで下書きを編集（指の操作だけ。ボタンも残す）
  const mobile = () => window.matchMedia("(max-width:760px)").matches;
  function swipeable(art, c) {
    const sw = swipeActions(c, tab), canA = Boolean(sw.right), canR = Boolean(sw.left), canE = can(c, "edit");
    if (!canA && !canR && !canE) return;
    art.classList.add("swipe");
    // 引いた向きに、傾いた枠のスタンプとカード全体の色が、しきい値に近づくほど濃く出る
    const tint = el("div", "swipe-tint"), stA = el("div", "swipe-stamp swipe-adopt", sw.right === "schedule" ? "予約" : "採用"), stR = el("div", "swipe-stamp swipe-reject", "却下");
    for (const n of [tint, stA, stR]) n.setAttribute("aria-hidden", "true");
    art.prepend(tint, stA, stR);
    let x0 = 0, y0 = 0, dx = 0, mode = null, pid = null, timer = null, t0 = 0, sign = 1;
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches; // 動きを控える設定では、カードを動かさずスタンプと色だけ出す
    const th = () => Math.min(110, art.offsetWidth * 0.28);
    const paint = (v) => {
      const k = Math.min(1, Math.abs(v) / th());
      stA.style.opacity = v > 0 ? String(k) : "0"; stR.style.opacity = v < 0 ? String(k) : "0";
      stA.style.transform = `rotate(-14deg) scale(${0.8 + 0.2 * (v > 0 ? k : 0)})`;
      stR.style.transform = `rotate(14deg) scale(${0.8 + 0.2 * (v < 0 ? k : 0)})`;
      tint.dataset.dir = v > 0 ? "adopt" : "reject"; tint.style.opacity = String(k * 0.14);
    };
    const reset = (anim) => {
      for (const n of [art, stA, stR, tint]) n.style.transition = anim ? "transform .35s cubic-bezier(.2,1.3,.4,1), opacity .25s ease-out" : "";
      art.style.transform = ""; art.classList.remove("dragging"); paint(0);
    };
    art.addEventListener("pointerdown", (e) => {
      if (e.pointerType !== "touch" || busy || e.target.closest("button,a,input,textarea,label")) return;
      x0 = e.clientX; y0 = e.clientY; dx = 0; t0 = performance.now(); mode = "wait"; pid = e.pointerId; reset(false);
      const r = art.getBoundingClientRect(); sign = e.clientY - r.top < r.height / 2 ? 1 : -1; // 上を持てば下を軸に、下を持てば上を軸に傾く
      art.style.transformOrigin = sign > 0 ? "50% 110%" : "50% -10%";
      if (canE) timer = setTimeout(() => {
        if (mode !== "wait") return;
        mode = null; if (navigator.vibrate) navigator.vibrate(15);
        editing = { id: c.id, dirty: () => false }; render();
      }, 550);
    });
    art.addEventListener("pointermove", (e) => {
      if (e.pointerId !== pid || !mode) return;
      const mx = e.clientX - x0, my = e.clientY - y0;
      if (mode === "wait" && (Math.abs(mx) > 10 || Math.abs(my) > 10)) {
        clearTimeout(timer);
        mode = Math.abs(mx) > Math.abs(my) * 1.2 && (canA || canR) ? "swipe" : null;
        if (mode === "swipe") { art.setPointerCapture(pid); art.classList.add("dragging"); }
      }
      if (mode !== "swipe") return;
      dx = (mx > 0 && !canA) || (mx < 0 && !canR) ? mx * 0.2 : mx; // できない向きは少しだけ動かして戻す
      if (!still) art.style.transform = `translateX(${dx}px) rotate(${sign * dx / 18}deg)`;
      paint(dx);
    });
    const end = (e) => {
      if (e.pointerId !== pid) return;
      clearTimeout(timer); const m = mode; mode = null;
      if (m !== "swipe") return;
      const fast = Math.abs(dx) / Math.max(1, performance.now() - t0) > 0.6 && Math.abs(dx) > 40; // はじいたら短くても決める
      const action = (dx > th() || (fast && dx > 0)) && canA ? sw.right : (dx < -th() || (fast && dx < 0)) && canR ? sw.left : null;
      if (!action) { reset(true); return; }
      const dir = swipeDir(action, sw); // 予約も採用と同じ右（2026-12-03 清水さん：予約でも却下の印が出ていた）
      paint(dir * th());
      const run = () => (action === "schedule" ? scheduleNow(c) : decide(c, action, true));
      if (still) { run(); return; }
      art.style.transition = "transform .3s ease-in, opacity .3s ease-in";
      art.style.transform = `translateX(${dir * window.innerWidth * 1.3}px) rotate(${sign * dir * 28}deg)`; art.style.opacity = "0";
      if (navigator.vibrate) navigator.vibrate(10);
      setTimeout(run, 260);
    };
    art.addEventListener("pointerup", end);
    art.addEventListener("pointercancel", (e) => { if (e.pointerId === pid) { clearTimeout(timer); mode = null; reset(true); } });
    art.addEventListener("contextmenu", (e) => e.preventDefault()); // 長押しで端末のメニューを出さない
  }

  function editView(c) {
    // 入力の値は editing.values に持ち、再描画（保存中・保存の失敗）でも消さない。成功か破棄のときだけ消す
    if (!editing.values) editing.values = { text: c.draft.text, reply: c.draft.reply, fix: false, base: { text: c.draft.text, reply: c.draft.reply } };
    const v = editing.values;
    editing.dirty = () => v.text !== v.base.text || v.reply !== v.base.reply || v.fix;
    const art = el("article", "post");
    art.append(ctxLine(c));
    const t1 = el("textarea", "ds-textarea c-text"); t1.value = v.text; t1.setAttribute("aria-label", "ポスト");
    const c1 = el("span", "count");
    const upd = () => { v.text = t1.value; const n = count(t1.value); c1.textContent = `${n} / ${MAX}`; c1.classList.toggle("over", n > MAX); };
    t1.addEventListener("input", () => { upd(); sync(); }); upd();
    const t2 = el("textarea", "ds-textarea c-reply"); t2.value = v.reply; t2.setAttribute("aria-label", "返信");
    t2.addEventListener("input", () => { v.reply = t2.value; sync(); });
    const chk = el("label", "ds-row check"); const cb = el("input"); cb.type = "checkbox"; cb.checked = v.fix; chk.append(cb, "数字の誤りを直した");
    cb.addEventListener("change", () => { v.fix = cb.checked; sync(); });
    art.append(postRow(false, wrap(t1, c1)), postRow(true, wrap(t2)));
    const extra = el("div", "editor"); extra.append(chk); art.append(extra);
    const bar = el("div", "bar edit-bar"); const acts = el("div", "ds-row");
    const save = busyBtn(btn("保存", "ds-btn-primary", async () => {
      if (save.getAttribute("aria-disabled") === "true") return;
      const r = await post("/api/draft", { candidate_id: c.id, base_version: c.draft.version, text: v.text, reply: v.reply, note: "", number_fix: v.fix ? 1 : 0 }, null, "save:" + c.id);
      if (r) { editing = null; await load(); toast("保存しました"); } else render();
    }), "save:" + c.id);
    function sync() { save.setAttribute("aria-disabled", String(!editing.dirty())); } // 何も変えていない間の保存は押せない見た目（U23）
    acts.append(btn("キャンセル", "ds-btn-quiet", async () => { if (await confirmLeave()) { editing = null; render(); } }), save);
    sync();
    bar.append(el("span"), acts); art.append(bar);
    if (!editing.focused) { editing.focused = true; requestAnimationFrame(() => { t1.focus(); t1.setSelectionRange(0, 0); t1.scrollTop = 0; }); }
    return art;
  }

  function openBulk() {
    // 選んだ候補を一覧の順に、free_slots の早い順へ 1 本ずつ割り当てる。枠は選び直せる
    const items = data.adopted.filter((c) => picked.has(c.id));
    const free = data.free_slots;
    const dlg = $("bulk-dlg"); const body = $("bulk-body"); body.replaceChildren();
    const err = el("div", "ds-field-error"); err.hidden = true; err.setAttribute("role", "alert");
    const show = (msg) => { err.textContent = msg; err.hidden = false; };
    const slotsBtn = el("button", "ds-link slots-open", "投稿の時間帯"); slotsBtn.type = "button";
    slotsBtn.addEventListener("click", async () => { if (await closeDlg(dlg)) openSlots(); });
    body.append(slotsBtn, err);
    const rows = items.map((c, i) => {
      const r = el("div", "bulk-row");
      const s = el("select", "ds-select bulk-slot"); s.setAttribute("aria-label", "投稿日時");
      const none = el("option", null, "—"); none.value = ""; s.append(none);
      for (const w of free) { const o = el("option", null, fs(w)); o.value = w; s.append(o); }
      s.value = free[i] || "";
      const msg = el("span", "ds-field-error bulk-err"); msg.hidden = true;
      const head = el("span", "bulk-head", c.draft.text.split("\n")[0]); head.title = head.textContent;
      const hit = el("label", "ds-input-hit bulk-hit"); hit.append(s);
      r.append(hit, head, msg); body.append(r);
      return { c, s, msg };
    });
    if (free.length < items.length) show("空いている枠が足りません");
    const init = rows.map((r) => r.s.value).join(); dlg.dirty = () => rows.map((r) => r.s.value).join() !== init;
    const go = btn(`${items.length}本を予約`, "ds-btn-primary", async () => {
      for (const r of rows) r.msg.hidden = true;
      const reason = bulkCheck(rows.map((r) => r.s.value));
      if (reason) return show(reason);
      if (busy) return;
      go.setAttribute("aria-busy", "true");
      const res = await post("/api/schedule_bulk", { items: rows.map((r) => ({ candidate_id: r.c.id, base_version: r.c.draft.version, scheduled_at: r.s.value })) }, (reason, cid) => {
        const r = rows.find((x) => x.c.id === cid); // 失敗は面の中に出す（トーストは面の裏に隠れる）
        if (r) { r.msg.textContent = reason; r.msg.hidden = false; } else show(reason);
      });
      go.removeAttribute("aria-busy");
      if (res) { const n = items.length; picked.clear(); dlg.dirty = null; dlg.close(); await load(); toast(`${n}本を予約しました`); return; }
      render();
    });
    $("bulk-foot").replaceChildren(btn("キャンセル", "ds-btn-quiet", () => closeDlg(dlg)), go);
    dlg.showModal();
  }

  function openSlots() {
    // 投稿の時間帯：開始（時）・終了（時）・間隔（時間）から 1 日の枠を作る。数は打たせず選ばせる（iPhone はホイール、PC はプルダウン）
    const dlg = $("slots-dlg"); const body = $("slots-body"); body.replaceChildren();
    const pick = (label, value, min, max, fmt) => {
      const f = el("label", "ds-field slot-field"); const i = el("select", "ds-select");
      for (let n = min; n <= max; n++) { const o = el("option", null, fmt(n)); o.value = String(n); i.append(o); }
      i.value = String(value); const hit = el("span", "ds-input-hit"); hit.append(i);
      f.append(el("span", "ds-label", label), hit); return [f, i];
    };
    const s = data.slots;
    const [f1, start] = pick("開始（時）", s.start, 0, 23, (n) => `${n}:00`);
    const [f2, end] = pick("終了（時）", s.end, 1, 46, hourLabel);
    const [f3, step] = pick("間隔（時間）", s.step, 1, 12, (n) => `${n}時間`);
    const row = el("div", "slot-row"); row.append(f1, f2, f3);
    const chips = el("div", "ds-tags slot-chips"); const note = el("div", "count");
    const err = el("div", "ds-field-error"); err.hidden = true; err.setAttribute("role", "alert");
    const upd = () => {
      const hs = hoursOf(+start.value, +end.value, +step.value);
      chips.replaceChildren(...hs.map((h) => el("span", "ds-tag", hourLabel(h))));
      note.textContent = `1日${hs.length}本`;
    };
    for (const i of [start, end, step]) i.addEventListener("change", upd);
    upd(); body.append(row, chips, note, err);
    const init = [start.value, end.value, step.value].join(); dlg.dirty = () => [start.value, end.value, step.value].join() !== init;
    const save = btn("保存", "ds-btn-primary", async () => {
      if (busy) return;
      save.setAttribute("aria-busy", "true");
      const r = await post("/api/slots", { start: Number(start.value), end: Number(end.value), step: Number(step.value) },
        (reason) => { err.textContent = reason === SAVE_FAIL ? "開始・終了・間隔を見直してください" : reason; err.hidden = false; });
      save.removeAttribute("aria-busy");
      if (!r) return;
      await load(); dlg.dirty = null; dlg.close(); toast("保存しました");
    });
    $("slots-foot").replaceChildren(btn("キャンセル", "ds-btn-quiet", () => closeDlg(dlg)), save);
    dlg.addEventListener("close", () => { if (picked.size) openBulk(); }, { once: true }); // まとめて予約から来たので、閉じたら戻る
    dlg.showModal();
  }

  // カレンダー。日ごとに未確認の数を札で出し、候補のある日を押すとその日の候補だけを一覧に出す（2026-12-02 清水さん）
  function openCal() {
    calMonth = (onlyDay || data.day).slice(0, 7); drawCal(); $("cal-dlg").showModal();
  }
  function monthAdd(ym, n) {
    const [y, m] = ym.split("-").map(Number); const d = new Date(Date.UTC(y, m - 1 + n, 1));
    return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`;
  }
  async function pickDay(day) {
    if (!(await confirmLeave())) return;
    onlyDay = day === today() ? null : day; tab = "cand"; sel = null; editing = null;
    await load();
  }
  function drawCal() {
    const [y, m] = calMonth.split("-").map(Number);
    $("cal-t").textContent = `${y}年${m}月`;
    const byDay = new Map(data.cal.map((x) => [x.day, x]));
    const min = data.cal.length ? data.cal[0].day.slice(0, 7) : today().slice(0, 7), max = today().slice(0, 7);
    $("cal-prev").disabled = calMonth <= min; $("cal-next").disabled = calMonth >= max;
    const grid = el("div", "cal-grid");
    for (const w of WD) grid.append(el("div", "cal-wd", w));
    const first = new Date(Date.UTC(y, m - 1, 1)).getUTCDay(), days = new Date(Date.UTC(y, m, 0)).getUTCDate();
    for (let i = 0; i < first; i++) grid.append(el("div"));
    for (let dd = 1; dd <= days; dd++) {
      const key = `${calMonth}-${String(dd).padStart(2, "0")}`, info = byDay.get(key);
      const b = el("button", "cal-day"); b.type = "button"; b.disabled = !info;
      b.append(el("span", "cal-num", String(dd)));
      // 札は投稿済み（青）と候補（緑。未確認の数）の 2 種類（2026-12-03 13:33 清水さん）
      const pills = el("span", "cal-pills");
      if (info && info.posted) pills.append(el("span", "cal-pill cal-posted", String(info.posted)));
      if (info && info.open) pills.append(el("span", "cal-pill cal-open", String(info.open)));
      if (pills.childElementCount) b.append(pills);
      if (key === today()) b.dataset.today = "true";
      if (key === (onlyDay || data.day)) b.setAttribute("aria-current", "date");
      b.setAttribute("aria-label", `${m}月${dd}日` + (info ? `、投稿済み${info.posted || 0}本、候補${info.open}本` : ""));
      b.addEventListener("click", () => { $("cal-dlg").close(); pickDay(key); });
      grid.append(b);
    }
    const legend = el("div", "cal-legend");
    for (const [cls, t] of [["cal-posted", "投稿済み"], ["cal-open", "候補"]]) { const k = el("span", "cal-key"); k.append(el("span", "cal-dot " + cls), el("span", null, t)); legend.append(k); }
    $("cal-body").replaceChildren(grid, legend);
  }
  $("day").addEventListener("click", openCal);
  $("cal-prev").addEventListener("click", () => { calMonth = monthAdd(calMonth, -1); drawCal(); });
  $("cal-next").addEventListener("click", () => { calMonth = monthAdd(calMonth, 1); drawCal(); });
  $("cal-close").addEventListener("click", () => $("cal-dlg").close());
  $("cal-dlg").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); }); // 背面を押すと閉じる

  $("bulk-go").addEventListener("click", openBulk);
  $("pick-all").addEventListener("change", (e) => {
    picked.clear();
    // 1 回のまとめて予約は 40 本まで（SPEC 3.6）。「すべて」も一覧の上から 40 本だけ選ぶ
    if (e.target.checked) for (const c of data.adopted) if (can(c, "schedule") && picked.size < 40) picked.add(c.id);
    render();
  });
  // 入力のある面は、変えた後に閉じる（✕・キャンセル・Esc）ときだけ確かめる
  async function closeDlg(dlg) {
    if (dlg.dirty && dlg.dirty() && !(await ask(LEAVE_Q, "破棄"))) return false;
    dlg.dirty = null; dlg.close(); return true;
  }
  for (const id of ["bulk", "slots"]) {
    const dlg = $(`${id}-dlg`);
    $(`${id}-close`).addEventListener("click", () => closeDlg(dlg));
    dlg.addEventListener("cancel", (e) => { e.preventDefault(); closeDlg(dlg); });
  }
  // 書きかけのまま読み込み直す・閉じるときは確かめる（保存は押したときだけなので、ここで消えると戻らない）
  window.addEventListener("beforeunload", (e) => { if (editing && editing.dirty()) { e.preventDefault(); e.returnValue = ""; } });
  // iPhone でキーボードが開いたら、キーボードに隠れる分だけ編集の帯を持ち上げる（G38）。
  // スマートフォンの幅では帯は固定の .split の中に留まり、留まる下端は .split の下端から下の余白（ホームのバーの分を含む）を引いた所になる。
  // そこから見えている範囲の下端までの差を --xc-kb にする（負なら下の余白へ下ろす）。
  // 見えている範囲の上端は要素の座標で pageTop - scrollY。iOS はキーボードを開くと文書そのものを送り（scrollY）、offsetTop にもその分を重ねて返す。
  // 以前は innerHeight - height - offsetTop を足していたため、キーボードを閉じていても下の余白の分、開くとさらにずれて、帯が欄の途中に浮いた
  // （2026-12-05 15:00 清水さんの iPhone。シミュレーターの Safari で値を実測して直した）
  if (window.visualViewport) {
    const vv = window.visualViewport;
    const root = document.documentElement;
    const kb = () => {
      const visBottom = vv.pageTop - window.scrollY + vv.height;
      const s = document.querySelector(".split");
      let lift;
      if (s && getComputedStyle(s).position === "fixed") {
        const bottom = s.getBoundingClientRect().bottom;
        const open = vv.height < window.innerHeight - 40; // iOS はキーボードを開くと innerHeight も縮めるので、.split の下端との差では開閉を見分けられない（ホーム画面のアプリで実測）
        root.classList.toggle("kb-open", open); // 開いている間は帯の下にホームのバーの分を空けない
        lift = bottom - parseFloat(getComputedStyle(s).paddingBottom) - visBottom;
      } else {
        lift = Math.max(0, window.innerHeight - visBottom);
      }
      root.style.setProperty("--xc-kb", `${Math.round(lift)}px`);
    };
    vv.addEventListener("resize", kb); vv.addEventListener("scroll", kb); window.addEventListener("scroll", kb); kb();
  }
  // 開き直したときに前の位置へ戻さない（2026-12-03 17:13 清水さん「アプリを開いた最初の時点や、アプリを更新したときには、最上部にいくようにしてほしい」）。
  // iPhone はホーム画面のアプリを裏で生かしておき、開くと前の位置のまま見せるので、表に戻るたびに一番上へ戻す
  // （初めは 5 分より長く裏にいたときだけにしたが、17:50 清水さん「一番上からは出ない」）。書きかけと、確かめの面を開いているときは動かさない
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !editing && !document.querySelector("dialog[open]")) toTop();
  });
  window.addEventListener("pageshow", (e) => { if (e.persisted) toTop(); });

  // 引いて更新（2026-12-04 17:21 清水さん）。スマートフォンの幅でだけ、一番上で下へ引いて離すと読み直す。
  // 送られる箱は .split（固定の箱）なので一番上は .split の scrollTop で見る。印は箱の外に重ね、箱には transform も余白も足さない（上のぼけ・タブの送りに響かせない）。
  // touch のイベントを passive で聞くだけで、スクロールは止めない（カードは touch-action:pan-y なので縦の動きはブラウザが取る）。
  // 書きかけ・送っている間・面を開いている間・アナリティクスの全画面では動かさない。読み直すのは今の日・タブ・選んだ候補のまま /api/day だけ。
  // 配置の版が開いたときと違っていたら、ページごと読み込み直す（裏で生き続けるホーム画面のアプリが新しい JS を取る道を兼ねる）
  const pullMark = el("div", "pull-mark"); pullMark.setAttribute("aria-hidden", "true"); pullMark.append(el("span", "ds-spinner"));
  document.body.append(pullMark);
  let pull = null, pulling = false, bootVersion;
  const pullPaint = (d) => {
    pullMark.style.transform = `translate(-50%, ${d}px) rotate(${d * 4}deg)`;
    pullMark.style.opacity = String(Math.min(1, d / PULL_TH));
    pullMark.classList.toggle("ready", d >= PULL_TH);
  };
  const pullReset = () => { pull = null; pullMark.classList.remove("spin", "ready"); pullMark.removeAttribute("role"); pullMark.removeAttribute("aria-label"); pullMark.setAttribute("aria-hidden", "true"); pullMark.style.transform = ""; pullMark.style.opacity = ""; };
  async function pullRefresh() {
    pulling = true; pullMark.classList.add("spin"); pullMark.removeAttribute("aria-hidden"); pullMark.setAttribute("role", "status"); pullMark.setAttribute("aria-label", "読み込み中");
    pullPaint(PULL_TH);
    try {
      await load();
      if (bootVersion && data && data.version && data.version !== bootVersion) { location.reload(); return; }
    } finally { pulling = false; pullReset(); }
  }
  document.addEventListener("touchstart", (e) => {
    const box = document.querySelector(".split");
    pull = null;
    if (!data || pulling || busy || editing || !mobile() || e.touches.length !== 1 || !box || !box.contains(e.target)) return;
    if (document.querySelector("dialog[open]") || document.body.classList.contains("dash-open") || e.target.closest("input,textarea,select")) return;
    if (box.scrollTop > 0) return;
    pull = { x0: e.touches[0].clientX, y0: e.touches[0].clientY, mode: null, d: 0 };
  }, { passive: true });
  document.addEventListener("touchmove", (e) => {
    if (!pull || e.touches.length !== 1) return;
    const dx = e.touches[0].clientX - pull.x0, dy = e.touches[0].clientY - pull.y0;
    if (pull.mode === null) pull.mode = pullDecide(dx, dy, document.querySelector(".split").scrollTop);
    if (pull.mode === "none") { pull = null; return; }
    if (pull.mode !== "pull") return;
    pull.d = pullDist(dy); pullPaint(pull.d);
  }, { passive: true });
  document.addEventListener("touchend", () => {
    if (!pull) return;
    const go = pull.mode === "pull" && pull.d >= PULL_TH;
    if (go) pullRefresh(); else pullReset();
  }, { passive: true });
  document.addEventListener("touchcancel", () => { if (pull && !pulling) pullReset(); }, { passive: true });
  pushState();
  load();
})();
