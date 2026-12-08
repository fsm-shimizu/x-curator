"""段階 3 の画面と応答の文言（SPEC_stage3 3.7 の表）。文言はここだけに置き、試験もこの定数で比べる（PLAN J6）。

2026-12-02 時点は SPEC 3.7 の文言のままの「案」。Task 9 で ui-writing を当てて清水さんの校正を取り、直すときはここだけを直す。
"""

# 札（候補の状態の横）
TAG_HANDED = "Buffer 済み"
TAG_SENDING = "渡し中"
TAG_WAITING = "送信待ち"
TAG_DRY_RUN = "出さない"

# 候補の状態（store.state_of が返す段階 3 の名前）
ST_EXPIRED = "時刻切れ"
ST_CHECK = "確認が必要"
ST_DRY_RUN = "試運転の予約"

# 知らせの帯
BAND_PAUSED = "投稿を止めています：{reason}"
BAND_CHECK = "確認が必要な投稿が {n} 件あります"

# 押すもの
BTN_PAUSE = "投稿を止める"
BTN_RESUME = "投稿を再開"
BTN_PAUSE_OK = "止める"
BAND_SHOW = "表示"  # 確認が必要の帯から候補を開く（3.7 の表に無いので足した案）

# 確認の面（3.7）
Q_PAUSE = "予約済みの投稿を止めますか？"
PAUSE_NOTE = "Buffer が送り始めた投稿は止まりません"

# 照合の面の見出しと、投稿済みの行のリンク（3.7 の表に無いので足した案）
HEAD_RELATED = "この予約の Buffer の投稿"
HEAD_FOREIGN = "前後 48 時間のほかの Buffer の予約"
LINK_X = "X の投稿"
URL_LABEL = "X の投稿の URL（任意）"  # 照合で「X に出ている」を選ぶときに貼る（3.6）。案
COLS = {"status": "状態", "due": "予約の日時", "link": "X の投稿", "head": "本文の先頭"}
BUFFER_STATUS = {"scheduled": "予約済み", "sending": "送信中", "sent": "投稿済み", "error": "エラー", "draft": "下書き",
                 "needs_approval": "承認待ち"}

# 照合の選択肢（POST /api/handoff/resolve の choice と画面の文）
CHOICES = {"posted": "X に出ている", "posted_no_reply": "投稿だけ X に出ている", "not_posted": "出ていない（採用済みに戻す）"}

# 409・400 の理由
R_HANDOFF = "Buffer との照合が済んでいません"
R_TEN_MIN = "投稿の 10 分前を過ぎたため変更できません"
R_BUSY = "送信の処理中です。少し待ってからもう一度お試しください。"
R_WITHDRAW_UNKNOWN = "Buffer の予約を取り消せたか分かりません"
R_WITHDRAW_FAILED = "Buffer の予約を取り消せませんでした"
R_WITHDRAWN_REPICK = "Buffer の予約は取り消しました。日時を選び直してください。"
R_CHECK_LEFT = "確認が必要な投稿があります"
R_LEAD = "15 分より先の日時を選択してください"
R_UNREADABLE = "Buffer を読めませんでした"
R_DELETE_FAILED = "Buffer の予約を消せませんでした。Buffer の画面で消してから、もう一度選んでください。"
R_POSTED_FOUND = "Buffer に出た投稿があります"
R_NOT_YET = "予約の時刻を過ぎるまで「出ていない」は選べません"  # SPEC 3.6 の 3 の表
R_PAUSED_NOW = "投稿を止めています"  # 「今すぐ投稿」を止めている間に押したとき（2026-12-03）
R_REPLY = "返信をURLだけにしてください"  # 段階 3 で予約の時点に返信の検査で断るとき（3.7 の表に無いので足した案）

# 「今すぐ投稿」（2026-12-03 清水さん。WORKS/post-now/SPEC-draft.md）
BTN_POST_NOW = "今すぐ投稿"
Q_POST_NOW = "今すぐ X に投稿しますか？"
BTN_POST_NOW_OK = "投稿"
POST_NOW_DONE = "X に投稿しています"

# 打ち切り
TIMEOUT = "応答がありませんでした。再読み込みして状態を確かめてください。"

# 通知（macOS）
N_PAUSED = "x-curator の投稿を止めました：{reason}"
N_LEFT_IN_BUFFER = "Buffer の予約は残っています"  # 取り下げられないときに足す（PLAN 5b の m1）
N_DELAY = "Buffer の送信が遅れています"
N_UNREAD = "Buffer の投稿を 60 分読めていません"
N_REPLY_MISSING = "返信が見当たりません"
N_MISMATCH = "X に出た本文が予約した版と違います"
N_EXPIRED = "時刻までに Buffer へ渡せなかった予約があります"
N_REJECTED = "Buffer が予約を受け付けませんでした：{reason}"
N_ROW_FAILED = "Buffer か X の読み戻しで想定外の形がありました"
N_CANT_READ_POSTS = "止めた後の Buffer の予約を 30 分読めていません"

# 記録の理由（handoffs.detail。照合の画面に出る）
D_OVER_700 = "700字を超えています"  # 段階 1 の検査の文と同じ
D_REPLY_NOT_URL = "返信がURLでない"   # 段階 1 の機械の検査の札と同じ
D_RETRY_429 = "Buffer の回数の上限（429）"
D_RESPONSE_DIFFERS = "Buffer の応答が予約と違う"
D_RESPONSE_UNKNOWN = "Buffer の応答が分からない（{kind}）"
D_BUFFER_STATE = "Buffer の状態: {status}"
D_TRACE = "Buffer に出た形跡: {what}"
D_WITHDRAWN_CHECK = "取り下げた（照合で決める）"
D_WITHDRAW_FAILED = "取り下げに失敗した予約がある"
D_BEFORE_CANCEL = "取り消しの前の読み取り: {result} {status}"
D_DELETE_UNCLEAR = "deletePost の結果がはっきりしない"
D_REPLY_BY_HAND = "返信は手で出す"
D_BUFFER_ERROR = "Buffer のエラー: {message}"
D_ROW_FAILED = "読み戻しで想定外の形（{kind}）"

# 有効にするとき・チャンネルの確かめで止める理由
E_CHANNELS = "Buffer のチャンネルが X の 1 つだけではありません"

# 止める理由
P_NO_SETTINGS = "Buffer の設定がありません"
P_BAD_KEY = "Buffer の API キーが使えません"
P_UNKNOWN = "Buffer に渡せたか分かりません"
P_INTERRUPTED = "前の実行が途中で終わった"
P_ERROR = "Buffer が投稿に失敗しました"
P_NOT_SCHEDULED = "Buffer の予約が見つからないか状態が違います"
P_MISMATCH = "本文の照合が一致しません"
P_MANUAL = "手で止めた"
P_PLAN_LIMIT = "Buffer のプランの上限が足りません"

# 通知（Web Push。SPEC_notify。2026-12-04 清水さん「推奨どおりで」。見本 WORKS/mock/dec04-analytics-notify.html）
PUSH_POSTED = "X に投稿しました"
PUSH_LAST1 = "予約が残り 1 件です"
PUSH_LAST1_BODY = "最後の予約は {when} です"
