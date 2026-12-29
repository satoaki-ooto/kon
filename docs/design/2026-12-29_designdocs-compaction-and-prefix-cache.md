# セッション Compaction の完全化と Prompt Prefix Cache の安定化

- Milestone: [Compaction and Prompt Prefix Cache](https://github.com/satoaki-ooto/kon/milestone/1)
- Tracking Issues: Phase 1 [#39](https://github.com/satoaki-ooto/kon/issues/39) / Phase 2 [#40](https://github.com/satoaki-ooto/kon/issues/40)

# 背景

`kon` は `pi` (`badlogic/pi-mono`) の設計思想を手本に、追記専用（append-only）JSONL のツリー型セッション構造や非破壊なコンテキスト圧縮（Compaction）を取り入れている。しかし初期移植時の簡易実装がそのまま残っており、長時間セッションやコスト効率の面で次の構造的問題を抱えている。

1. **2回目以降の Compaction と `/handoff` がコンテキスト上限超過で破綻する**
   現在の要約生成と `/handoff` は、過去の Compaction を無視した「全生ログ」を LLM に送信している。一方、要約時の出力トークン上限クランプは「圧縮後ビューのトークン数」を基準に計算するため、同一セッションで2回目の Compaction（または圧縮後の `/handoff`）が発生すると、入力トークン数がモデルのコンテキストウィンドウを超過して API 400 エラーで失敗する。
2. **Compaction 直後に直近の作業文脈がすべて揮発する**
   セッションエントリには直近メッセージ保持用のスキーマが用意されていたものの、実際には直近メッセージを1件も残さず全履歴を要約ペアのみに置き換えている。そのため圧縮直後のターンで、直前まで読んでいたコード片や進行中のツール実行結果が文脈から失われる。
3. **最も重いリクエストやセッション切り替えで Prompt Prefix Cache が壊れる**
   - Compaction と `/handoff` の LLM 呼び出しがツール定義なし（`tools=None`）で送信されている。プロバイダのキャッシュ階層は `tools → system → messages` の順であるため、コンテキストが最大化した一番高コストな瞬間に先頭からキャッシュミスを起こし、会話全体の再計算・再書き込み課金が発生している。
   - `/clear` と `/handoff` において、新規セッションヘッダに保存されるシステムプロンプトと、メモリ上の `Agent` が実際に送信し続けるシステムプロンプトが食い違っており、後から `/resume` した時点で未送信の prefix に切り替わってキャッシュミスになる。
   - システムプロンプトが単一文字列として構築され、毎回変化する `git status` や分単位の現在時刻が含まれているため、同一プロジェクト内で新規セッションや `/clear`・`/handoff` を行うたびにシステムプロンプト全体のキャッシュが無効化される。

なお、`pi` が持つアイドル時のアクティブな Cache Warming（定期的な keepalive リクエスト送信）についても導入可否を検証したが、`kon` が現在サポートするプロバイダ構成（GitHub Copilot や OpenAI Codex などの枠・サブスク課金系、自動キャッシュ系、Azure AI Foundry 経由の Claude 等）では多くの経路で枠消費や GPU 占有などの副作用が上回り、恩恵がある経路でもパッシブな Prefix 安定化の方が低リスクかつ低コストであることが判明したため、本設計ではパッシブ安定化と Compaction 完全化に集中する。

# 目的 = このプロジェクトのゴール

長時間・複数回の圧縮を伴うコーディングセッションでも直近の作業文脈を保ったまま破綻なく継続・引き継ぎ（Handoff）でき、かつ要約時やセッション切り替え時の不要な Prompt Prefix Cache ミスを起こさない状態にする。

# ゴールインパクト

- **長時間セッションの継続性**: 2回目以降の自動・手動 Compaction および圧縮済みセッションからの `/handoff` がコンテキスト上限超過（400 エラー）で失敗しなくなる。
- **圧縮直後の作業精度**: Compaction 後も直近のユーザー指示とツール実行結果（既定 20,000 トークン目安、有効ウィンドウの最大 30%）が生のまま保持され、同じファイルの再読み込みや手戻りを防ぐ。
- **キャッシュ効率の改善**: `/handoff`（圧縮ビュー全体を送る）および Compaction で `tools` 定義を維持することで、OpenAI 系の自動 Prefix Cache や `/handoff` の全履歴キャッシュ、Anthropic 系の `tools + 静的システムプロンプト` キャッシュが要約・引き継ぎ時もそのままヒットする（Anthropic 系で直近保持カットを行う Compaction 時の履歴後半キャッシュとのトレードオフは後述）。さらにシステムプロンプトの静的領域（基本指示・ガイドライン・`AGENTS.md`・スキル一覧）が `git status` 変化やセッション再作成を跨いで再利用可能になる。

# やること

- **反復要約（Iterative Summarization）と `/handoff` の圧縮ビュー・出力予算クランプ対応**: 全生ログではなく「現在の圧縮後ビュー（前回の要約＋保持メッセージ＋新規メッセージ）」を入力として要約・引き継ぎプロンプトを生成し、出力トークン予算クランプ、全経路でのストリーム解放（`aclose()`）、および非 `STOP` 終了（`LENGTH` / `ERROR` 等）・空出力・ストリームエラー時の履歴保護ガードを両方に適用する。
- **直近コンテキスト保持（`keep_recent_tokens`）**: `[compaction] keep_recent_tokens = 20000` を設定に追加し、プロバイダのメッセージ整合性制約（ツール呼び出しと結果のペア等）を壊さない `UserMessage` 境界で直近メッセージを保持する。
- **セッションスキーマ `version = 2`（`CURRENT_VERSION = 2`）の導入・バージョン検証・エントリ形状判別**: 旧バージョンの `kon` が新しい圧縮セッションを不完全な文脈のまま黙って再開することを防ぐため、新規セッションのバージョンを `2` に引き上げて読み込み時のバージョン範囲検証（`1`〜`2`）を導入するとともに、`CompactionEntry` はエントリ自身の形状で新旧を判別して v1 再開セッションへの追記混在も安全に扱う。
- **要約・Handoff 時の `tools` 維持と異常系フォールバック**: 本ループと同一のツール定義を渡して Prefix Cache を維持し、初回がツール呼び出し（`stop_reason == TOOL_USE`、前置きテキスト付きを含む）または（`STOP` かつ空テキスト）だった場合のみ初回ストリームを閉じて `tools=None` で1回だけ再試行する（`LENGTH` / `ERROR` 等は再試行せず即中止し、再試行結果も `STOP` かつ非空テキストでなければ中止して生履歴を保護する）。
- **システムプロンプトの単一生成・ライフサイクル整合と静的／動的ブロック分離**:
  - `/new`・`/clear`・`/handoff` のすべてで、コンテキストを再読み込みしてシステムプロンプトを1回だけ生成し、`Agent` と新セッションヘッダの双方に同一値を設定する。
  - システムプロンプトを「静的領域（基本プロンプト・ツールガイドライン・`AGENTS.md`・名前順ソート済みスキル）」と「動的領域（Git コンテキスト・日付粒度の現在日 `%A, %Y-%m-%d`・作業ディレクトリ）」に分離し、Anthropic 系プロバイダでは静的領域の末尾にキャッシュブレークポイントを配置する。

# やらないこと

- **アクティブな Cache Warming（アイドル時・ツール実行中の keepalive 送信）**: サブスクリプション枠（GitHub Copilot の Premium Request や Codex レート制限）の浪費、ローカル LLM の GPU 占有、非 adaptive 思考モデルでの API 制約衝突、非同期排他制御の複雑化を招くため導入しない。
- **Extended Cache TTL（1時間／12時間キャッシュ）の設定追加**: 書き込み単価割増（1.25倍→2倍）の損益が利用形態に強く依存し、互換エンドポイントでの未対応リスクもあるため、今回は設定スキーマを増やさず標準 TTL のままとする。
- **アシスタントターン途中での分割保持（Split-turn Compaction）**: ツールループ途中の `AssistantMessage` 境界で履歴を切断すると、思考ブロック制約や連続アシスタントロール回避のための合成メッセージ挿入が複雑化するため、カット境界は `UserMessage` 直前に限定する。
- **直結 Anthropic プロバイダの新設**: 現行のプロバイダ構成（Azure AI Foundry / GitHub Copilot / OpenAI 系 / 互換エンドポイント）のままキャッシュ効率を改善する。

# 概要

## 変更の地図

### 境界と差分(静的)

Before では `Compaction` と `Handoff` が `Session` の全生ログ（`all_messages`）を直接参照し、`tools=None` で `LLM Provider` を呼び出していた。また `ConversationRuntime` のセッション再作成時に `SessionHeader` と `Agent` のシステムプロンプトが乖離し、単一文字列のシステムプロンプト末尾にある動的情報が全体のキャッシュ境界を巻き込んでいた。

After では `Session`（v2 スキーマ）が「直近保持対応の圧縮ビュー」を一元提供し、`Compaction`・`Handoff`・`Agent` のすべてがその圧縮ビューと同一 `tools` 定義を共有する。システムプロンプトは静的パートと動的パートに構造化され、プロバイダ層が静的パート終端にキャッシュ境界を置く。

```mermaid
flowchart TB
  subgraph Before["Before: 現行の境界"]
    Config1["Config (on_overflow, buffer_tokens)"] --> Agent1["Agent Loop"]
    Session1["Session (v1, version未検証 / keep-nothing messages)"]
    Agent1 -->|"messages + tools"| Provider1["LLM Provider (単一 system cache_control)"]
    Compaction1["Compaction"] -->|"all_messages, tools=None"| Provider1
    Handoff1["Handoff"] -->|"all_messages, tools=None"| Provider1
    Session1 --> Compaction1
    Session1 --> Handoff1
    Runtime1["ConversationRuntime (/clear, /handoff)"] -->|"新規 prompt 保存"| Session1
    Runtime1 -.->|"古い prompt 維持（不整合）"| Agent1
  end

  subgraph After["After: 変更後の境界"]
    Config2["Config (+ keep_recent_tokens = 20000)"] --> Compaction2["Compaction (反復要約 + カット探索 + 不完全応答1回再試行)"]
    Session2["Session (v2 + version範囲検証 / エントリ形状判別・UserMessage境界保持)"]
    PromptBuilder["SystemPrompt (静的パート + 動的パート分離 / skills決定順)"]
    Runtime2["ConversationRuntime (/new, /clear, /handoff で単一生成・統一)"] --> PromptBuilder
    PromptBuilder --> Session2
    PromptBuilder --> Agent2["Agent Loop"]
    Agent2 -->|"圧縮ビュー + tools + 構造化 prompt"| Provider2["LLM Provider (静的 system 境界 + 履歴境界 cache_control)"]
    Compaction2 -->|"カット前圧縮ビュー + 同一 tools"| Provider2
    Handoff2["Handoff (出力クランプ + 不完全応答1回再試行)"] -->|"圧縮ビュー + 同一 tools"| Provider2
    Session2 --> Agent2
    Session2 --> Compaction2
    Session2 --> Handoff2
  end
```

### データの流れ(動的)

#### 1. 反復 Compaction と `tools` 付き Prefix Cache 再利用・フォールバック（Phase 1 + Phase 2 完了後の全体フロー）

※ カット探索・反復要約・空応答ガードは Phase 1、`tools` 引き渡しと `tools=None` への再試行は Phase 2 で導入する。

```mermaid
sequenceDiagram
  participant AgentLoop as Agent / Runtime
  participant Sess as Session (v2)
  participant Comp as Compaction
  participant LLM as LLM Provider

  AgentLoop->>Sess: 現在の圧縮ビュー（前回要約 + 保持分 + 新規履歴）を取得
  AgentLoop->>Comp: overflow 検知または /compact 実行
  Comp->>Comp: keep_budget 内で末尾から UserMessage 境界を逆順探索 (min(設定値, floor(usable*30%), usable - est(system+tools) - R - est(固定文言)))
  Comp->>LLM: カット前ビュー + 要約指示 + 同一 tools (max_tokens = summary_max_tokens(cw, est(system+tools+カット前+指示), R))
  Note over Comp,LLM: OpenAI 系はカット前全履歴、Anthropic 系は tools + 静的 system (および保持なし時や TTL 内のカット前境界) がヒット
  alt 初回が stop_reason == STOP かつ非空テキストの場合
    LLM-->>Comp: 要約テキスト (finally で stream.aclose())
    Comp->>Sess: CompactionEntry (kept_from_entry_id) を追記
    Note over Sess: 次ターン以降の圧縮ビュー = 要約ペア + kept_from_entry_id 以降の履歴
  else 初回が TOOL_USE または (STOP かつ空テキスト) の場合
    LLM-->>Comp: ツール呼び出しまたは空テキスト (finally で初回 stream.aclose())
    Comp->>LLM: tools=None にフォールバックして1回だけ再要約
    alt 再試行が stop_reason == STOP かつ非空テキストの場合
      LLM-->>Comp: 要約テキスト (finally で2回目 stream.aclose())
      Comp->>Sess: CompactionEntry (kept_from_entry_id) を追記
    else 再試行も非 STOP または空テキスト・StreamError の場合
      LLM-->>Comp: 失敗 (finally で2回目 stream.aclose())
      Comp-->>AgentLoop: aborted として中止（CompactionEntry 非追記・生履歴保護）
    end
  else 初回が LENGTH / ERROR 等または StreamError の場合
    LLM-->>Comp: 途中切断またはエラー (finally で stream.aclose())
    Comp-->>AgentLoop: 再試行せず aborted として中止（CompactionEntry 非追記・生履歴保護）
  end
```

#### 2. `/new`・`/clear`・`/handoff` 時のプロンプト単一生成と静的 Prefix 再利用（Phase 2）

```mermaid
sequenceDiagram
  participant Usr as User
  participant Runtime as ConversationRuntime
  participant Prompt as Context / Prompt Builder
  participant Sess as New Session (v2)
  participant LLM as LLM Provider

  Usr->>Runtime: /new, /clear, または /handoff 実行
  Runtime->>Prompt: コンテキスト再読込・単一生成 (AGENTS.md, sorted skills, 最新 git, 日付 %A, %Y-%m-%d)
  Prompt-->>Runtime: 最新の構造化 SystemPrompt (静的パート + 動的パート)
  Runtime->>Sess: SessionHeader に同一の最新 SystemPrompt を保存
  Runtime->>Runtime: Agent の SystemPrompt にも同一の最新値を設定
  Runtime->>LLM: 静的パート(cache_control) + 動的パート + メッセージ送信
  Note over Runtime,LLM: git status が変わっていても tools + 静的パートまでの Prefix Cache が再利用される
```

# 詳細設計

## コンポーネントと契約

### 1. セッション永続化（`Session` バージョン 2 とエントリ形状判別契約）

- 新規作成するセッションヘッダの既定バージョン定数（`CURRENT_VERSION`）を `2` とする。
- `Session` 読み込み時にヘッダバージョンの範囲検証を行う。受理するのは `1` と `2` のみとし、`version < 1` または `version > 2` の値は明示的な `ValueError` を送出して読み込みを拒否する。
- 新形式の `CompactionEntry` は、直近保持の先頭エントリを表す nullable な識別子（`kept_from_entry_id: str | None`）を持ち、保持なしの場合も含め JSON 上に必ず `"kept_from_entry_id"` キー（文字列または `null`、`exclude_none` しない）を出力する。旧バージョンで必須文字列だった `first_kept_entry_id` フィールドは `null` としても一切出力しない。また書き出し時に選ばれる `kept_from_entry_id` は必ず現在の圧縮ビュー内（前回の圧縮で保持された先頭エントリ、または前回保持なしなら前回の `CompactionEntry` 直後以降）のエントリとする。
- **混在セッション・シリアライズ形状判別・不正参照フォールバックの契約**:
  - `CompactionEntry` の復元解釈はヘッダの `version` 値ではなく **エントリ自身のキー有無（形状）** で決定する。
    - `"kept_from_entry_id"` キーが存在する（値が文字列または `null`）: 新形式として扱う（手編集等で両キーが同時に存在する場合も `"kept_from_entry_id"` を優先する）。`null` なら保持なし、文字列なら指定エントリ以降を保持する。
    - `"first_kept_entry_id"` キーのみが存在する: 旧形式として常に「直近保持なし（圧縮エントリ以降のみ保持）」として扱う。
    - どちらのキーも存在しない（または型不正）: バリデーションエラーとして読み込みを拒否する。
  - **未解決・範囲外・非 `UserMessage` 参照の安全なフォールバック**: `kept_from_entry_id` が非 `null` であっても、`active_entries` 上で直前の圧縮ビュー有効範囲内（前回の圧縮の実効保持開始点以降かつ当該 `CompactionEntry` より前）に存在しない場合や、`UserMessage` を保持する `MessageEntry` 以外を指している場合（ツリー移動や手編集・破損等）は、例外で読み込みを止めず警告を記録した上で「保持なし（`None` 相当）」にフォールバックする。
  - これにより、既存の `version = 1` セッションを新しい `kon` で `/resume` して追記式のまま新 Compaction を実行した場合（v1 ヘッダ＋新形式 `CompactionEntry` の混在ファイル）でも、再読み込み時に直近保持メッセージが黙って欠落しない。
  - 一方、バージョン検証を持たない既存の旧 `kon`（v1 実装）で新形式の `CompactionEntry` を含むセッション（保持なしの `"kept_from_entry_id": null` を含む）を開いた場合は、旧必須キー `first_kept_entry_id` 欠落によるバリデーションエラーで確実に停止し、中途半端な文脈での再開を防ぐ。

### 2. カットポイント探索と反復要約（`Compaction` / `Handoff` / `Config`）

- **設定契約と次ターン保持予算のクランプ式**: `[compaction]` に `keep_recent_tokens = 20000`（0 以上の整数、負数はバリデーションエラーで拒否）を追加する。
  - `usable = context_window - min(buffer_tokens, max_output_tokens, context_window // 4)`（`is_overflow` と同一）とし、要約出力予約枠 `R`（`fit_output_tokens` 適用後のプロバイダ出力上限、未設定時は `buffer_tokens`）を固定で見積もることでカット位置との循環依存を避ける（要約リクエスト側の `summary_max_tokens` も同じ上限 `R` 以下に抑えられるため整合する）。
  - 次ターンに持ち越す保持予算は `keep_budget = min(keep_recent_tokens, floor(usable * 0.30), usable - est(system + tools) - R - est(合成要約ペアの固定文言 + 続行メッセージ))` とする。これにより、圧縮直後の次ターンが即座に再 overflow する事態を防ぐ。
  - `keep_recent_tokens = 0`、`keep_budget <= 0`、または 1 ユーザーターン内の単一巨大ツールループで条件を満たす `UserMessage` 境界が存在しない場合は、中止せず保持なし（`kept_from_entry_id = None`）にフォールバックする。
- **カット境界の不変条件**: 保持範囲の先頭は必ず **`UserMessage` エントリ** とする。これにより、全プロバイダで 400 エラーの原因となる「孤立した `tool_result` / `function_call_output`」「署名付き `thinking` / `redacted_thinking` や `reasoning` アイテムの分断」「要約アシスタント直後の連続アシスタントロール」を構造的に排除する。
- **トークン見積もり**: 個別メッセージにはトークン実測値がないため、`文字数 / 4`（画像コンテンツは固定トークン見積もり）をベースに、同一圧縮区間内に実測 `usage` を持つ `AssistantMessage` が存在する場合は `直近実測コンテキストトークン数 / 現ビュー全体の文字数見積もり`（下限 `1.0`）で保守側に較正する（直近 `AssistantMessage` 以降に追加された未計測の `ToolResultMessage` 等も見積もりに加算する）。
- **反復要約・Handoff 入力・リクエスト出力予算クランプ・完了判定・ストリーム解放**:
  - Compaction は `all_messages` ではなく、現在の圧縮ビューのうちカットポイントより前のメッセージ列のみを要約対象にする。対象範囲に前回の要約ペアが含まれる場合は、「既存要約を更新・統合する」旨を明示した更新用プロンプトを使用する。`/handoff` も `all_messages` ではなく現在の圧縮ビュー全体を入力とする。
  - **要約・Handoff リクエストの出力予算**: `input_estimate = est(system + tools) + est(送信メッセージ列) + est(要約または handoff の指示メッセージ)` を `summary_max_tokens(context_window, input_estimate, provider_max_tokens)` に渡し、`_SUMMARY_MARGIN = 256` はトークナイズ丸め誤差専用として確保する。`context_window - input_estimate - _SUMMARY_MARGIN <= 0` の場合は既存の単体テストおよび小ウィンドウ無限ループ抑止（`did_compact` 制御）との互換性を維持するため `None`（プロバイダ既定値）を返し、プロバイダ側で超過エラーとなった場合は下記の異常系ガードで履歴無変更のまま中止する。
  - **厳密な完了判定とストリーム解放（Phase 1 から適用）**: 要約および `/handoff` が成功として採用されるのは **`StreamDone(stop_reason=StopReason.STOP)` で完了し、かつ空白除去後のテキストが非空の場合のみ** とする。`StreamError`、`StopReason.LENGTH`（出力上限到達による途中切断）、`StopReason.ERROR`、`StreamDone` 未到達、または空テキストの場合は不完全な出力で履歴を上書きせずエラー中止する。また Compaction・`/handoff` の双方は、開いたすべてのストリームを成功・例外・ガード中断・キャンセルの全経路で `try ... finally: await stream.aclose()` により確実にクローズする。

### 3. Prefix Cache の維持とシステムプロンプト構造化

- **要約・Handoff での `tools` 維持と再試行条件**:
  - Compaction と `/handoff` の LLM ストリーム呼び出しに、アクティブな `Agent` と同じ `tools` 定義を渡す。`tool_choice: none` はプロバイダ側のメッセージキャッシュを無効化するため指定せず、プロンプト内で「ツールを呼び出さずプレーンテキストのみを出力すること」を指示する。
  - 初回ストリームが `stop_reason == StopReason.TOOL_USE` で停止した場合（前置きテキストと `tool_use` を同時に返した不完全出力を含む）、または `stop_reason == StopReason.STOP` だが空白除去後のテキストが空だった場合に限り、初回ストリームを `aclose()` した上で `tools=None` で1回だけ再実行する。`StopReason.LENGTH` や `StopReason.ERROR` 等（`tools=None` でも回復しない終了理由）では再試行せず即座に中止し、再実行の結果も `StopReason.STOP` かつ非空テキストでなければエラー中止して既存の履歴を保護する（最初からアクティブなツールが空の場合は再試行せず1回で中止する）。
  - **Anthropic 系での直近保持カットと履歴キャッシュの関係**: `/handoff`（全圧縮ビュー送信）および `keep_recent_tokens = 0` の Compaction では直前ターンの末尾キャッシュ境界がそのまま含まれるため会話全体のキャッシュがヒットし、OpenAI 系の自動 Prefix Cache でもカット前までのブロックがそのままヒットする。Anthropic Messages API 系で `keep_recent_tokens > 0` により末尾を切り詰めて要約する場合は、`tools + 静的システムプロンプト` のキャッシュは常にヒットする一方、直前ターン末尾のメッセージ境界は切り詰め範囲外となる（カット点以前の境界が TTL・lookback 内に残っている場合のみ履歴キャッシュもヒットする）。要約精度と出力トークン余白を優先し、この挙動を採用する。
- **システムプロンプトの静的／動的分割**:
  - 静的パート: 基本プロンプト、有効ツールのガイドライン、`AGENTS.md` 群、スキル一覧（OS のディレクトリ走査順に依存しないようスキル名で決定的にソート）。
  - 動的パート: Git コンテキスト（有効時）、現在日付（時刻を落とした `%A, %Y-%m-%d` 形式）、カレントワーキングディレクトリ。
  - 単一文字列を必要とするプロバイダ（OpenAI 系）やセッションヘッダ保存用には両パートを結合した決定的な文字列を用い、先頭に静的パート・末尾に動的パートを配置することで自動 Prefix Cache の一致長を最大化する。Anthropic Messages API 系プロバイダでは `system` を2つのテキストブロックとして渡し、静的パートのブロック末尾に `cache_control` ブレークポイントを置くことで、`git status` や日付が変わっても `tools + 静的パート` 全体のキャッシュがヒットするようにする（互換経路を含む安全性のため、全パートでサロゲート除去を統一する）。
- **`/new`・`/clear`・`/handoff` 時のプロンプト単一生成と統一**: `/new`・`/clear`・`/handoff` のいずれでもプロジェクトコンテキストを再読み込みして最新のシステムプロンプトを**1回だけ**生成し、その同一文字列／構造を新セッションの `SessionHeader` とメモリ上の `Agent` の双方に設定する（2回別々に生成することによるタイミング差も排除する）。`/resume` 時は保存済みのセッションヘッダのシステムプロンプトをそのまま復元する。

## 重要な設計判断とトレードオフ

| 検討した論点 | 決定事項 | 考慮したシナリオ(なぜ避けたか / 許容したか) | 見直しの条件 |
| :--- | :--- | :--- | :--- |
| セッション JSONL のスキーマ互換・バージョン管理・v1 再開時の混在解釈 | `CURRENT_VERSION` を `2` に引き上げて読み込み時のバージョン範囲検証（`1`〜`2`）を導入し、新形式の `CompactionEntry` は旧必須キーを外した `kept_from_entry_id: str \| None` とする。復元時はヘッダ `version` ではなく**エントリ自身の形状**で新旧を判別する | (1) 古い `kon`（v1）で新形式の圧縮エントリを含むセッションを開いた際に黙って直近保持分が抜け落ちる事故を、必須キー欠落エラーで確実に防いだ。(2) 既存の v1 セッションを新 `kon` で `/resume` して追記（append-only）で圧縮した混在ファイルでも、JSONL 全体の書き換えなしで直近保持が正しく復元されるようにした | セッションスキーマにさらなる破壊的変更（ツリー分岐メタデータの刷新等）が必要になったとき |
| 直近保持トークン数（`keep_recent_tokens`）の公開とカット境界 | `[compaction] keep_recent_tokens = 20000` を設定公開（0 以上の整数、有効ウィンドウの 30% 上限クランプ、`0` で全要約）し、カット境界は `UserMessage` 直前のみに限定する | ツールループ途中の `AssistantMessage` で切断すると、孤立 `tool_result` や思考ブロック制約違反でプロバイダ API が 400 エラーを返すシナリオを構造的に防いだ。1ターン内で巨大ツール出力が続くケースは保持なしフォールバックを許容する | 1回のユーザー指示だけで数十回のツール呼び出しを行う自律長大ターンが主流になり、ターン内分割（split-turn）なしでは保持が常に 0 になる実害が確認されたとき |
| 直近保持カット時の要約入力範囲と Anthropic 履歴キャッシュのトレードオフ | 要約入力は「カットポイントより前の圧縮ビューのみ」とする（保持範囲を含めた全文送信はしない） | 保持範囲まで要約リクエストに送ると、出力トークン余白が最大 30% 削られて小ウィンドウで溢れやすくなり、保持範囲の内容が要約に重複混入するリスクがある。これを避けるため、Anthropic 系で `keep_recent_tokens > 0` のカットが発生した際は `tools + 静的 system` のキャッシュヒットを確保しつつ、直前末尾の履歴キャッシュ境界が外れうる点を許容した（OpenAI 系や `/handoff`、`keep_recent_tokens = 0` 時は履歴キャッシュもヒットする） | Anthropic 系従量課金プロバイダにおいて、Compaction 1回あたりの履歴キャッシュミスコストが実測上のボトルネックになり、中間ブレークポイントの追加維持が必要になったとき |
| `/handoff` の入力ソース・出力予算クランプ・予算枯渇時の挙動 | Compaction と同じ段階（Phase 1）で `/handoff` の入力も全生ログから「現在の圧縮ビュー」へ変更し、指示プロンプト込みの入力見積もりに基づく出力トークン上限クランプと `finally: aclose()` を適用する（予算が `<= 0` で枯渇した際は既存契約通り `None` を返してプロバイダ応答のエラーガードに委ねる） | Compaction だけ反復対応しても圧縮済みや上限間際のセッションで `/handoff` が 400 になる同根の破綻を防ぎつつ、小ウィンドウでの `did_compact` ループ抑止契約を壊さないようにした | 入力予算枯渇による中止が実運用で発生し、分割要約（chunked compaction）が必要になったとき |
| 要約・Handoff の完了受理条件（`StopReason.STOP` のみ）と `tool_use` 異常系 | 採用するのは `StopReason.STOP` かつ非空テキストのみとする。本ループと同じ `tools` を渡した初回が `TOOL_USE` または（`STOP` かつ空テキスト）のときだけ初回ストリームを閉じて `tools=None` で1回再試行し、`LENGTH`（上限途中切断）や `ERROR` 等は再試行せず即中止して生履歴を保護する | 前置き＋`tool_use` や `LENGTH` で末尾（残作業・関連ファイル一覧）が切れた不完全な要約で履歴を上書きして文脈を破壊するシナリオを防ぎつつ、モデル逸脱時だけ1回分のキャッシュミスを許容して完走させるバランスを採った | 極小コンテキストウィンドウ等で `LENGTH` 中止が頻発し、途中切断された要約でも採用する縮退モードが必要になったとき、または特定モデルで `tool_use` 再試行が常態化したとき |
| `/new`・`/clear`・`/handoff` 時のシステムプロンプト単一生成・更新方針 | 3操作すべてでコンテキストを再読み込みしてシステムプロンプトを1回だけ生成し、`Agent` と新セッションヘッダの双方に同一値を設定する | 古いプロンプトを引き継ぐと編集した `AGENTS.md` や最新 Git 状態が反映されないシナリオ、および2回別々に生成してヘッダと `Agent` が微妙にズレるシナリオの双方を避けた。動的パート変化によるキャッシュ無効化は静的／動的ブロック分離で吸収する | コンテキスト再読み込み（ファイル I/O や `git status` 実行）のレイテンシが大規模モノレポで体感遅延になったとき |
| アクティブな Cache Warming（keepalive）と Extended Cache TTL 設定の扱い | 両方とも今回は導入せず、設定変更を伴わないパッシブな Prefix Cache 安定化のみを実装する | Copilot / Codex 等の枠・サブスク課金でのリクエスト浪費、非 adaptive 思考モデルでの API エラー、TUI 非同期排他の複雑化を避けた。5〜60分の離席コストもまずは副作用ゼロのパッシブ施策の効果を見極める | 直結 Anthropic API プロバイダを追加したとき、または Azure AI Foundry 等の従量課金経路で5分以上の離席による cache write 再課金が実測コストの主因になったとき（まず `1h` Extended TTL の opt-in 設定から再検討する） |
| 段階分割と実行順序 | Phase 1（Compaction 完全化）と Phase 2（Prefix Cache 安定化）の2段階に分け、直列に実装・統合する | 両段階とも要約・Handoff・ランタイム境界に触れるため、並列ブランチで同時変更してマージ競合や振る舞いの食い違いを起こすリスクを避けた | Phase 1 が main にマージされた時点で Phase 2 を開始する |

## 変更の段階

1 Phase = 1 Issue = 1 OpenSpec change として、以下の順序で直列に進める。

- **Phase 1 ([#39](https://github.com/satoaki-ooto/kon/issues/39)): 反復 Compaction・直近コンテキスト保持・セッション v2 契約の確立**
  - **成果**:
    - `[compaction] keep_recent_tokens = 20000`（0 以上の整数、有効ウィンドウの 30% 上限クランプ、`0` で全要約）により、`UserMessage` 境界を保ったまま直近のやり取りを圧縮後も保持できる。
    - 同一セッションで複数回の Compaction および圧縮後の `/handoff` を実行しても、全生ログ再送や出力予算未クランプによるコンテキスト上限超過を起こさず、かつ空出力やストリームエラー時に履歴を壊さず反復要約・引き継ぎができる。
    - 新規セッションは `version = 2` で保存され、エントリ形状に基づく新旧判別によって v1 セッションの後方互換読み込みおよび v1 再開セッションへの新 Compaction 追記（混在セッション）を安全に扱いつつ、不正バージョン（`version < 1` または `version > 2`）や旧 v1 実装での新圧縮セッション誤読込が明示エラーで防止される。
  - **確かめ方**:
    - 複数ターン＋ツール呼び出しを含むセッションで1回目の Compaction 実行後、`Session.messages` に要約ペアに加えて `keep_recent_tokens` 予算内の直近 `UserMessage` 以降のターン（対応する `AssistantMessage` / `ToolResultMessage` ペアを欠損なく含む）が保持されていることを自動テストで確認できる。
    - `keep_recent_tokens = 0` のとき、および単一ターンが保持上限を超えるときに、孤立した `ToolResultMessage` を残さず保持なしにフォールバックすること、また負の `keep_recent_tokens` が設定バリデーションで拒否されることを自動テストで確認できる。
    - 1回目の Compaction 後にさらに履歴を積んで2回目の自動／手動 Compaction および `/handoff` を実行した際、LLM に渡される入力が全生ログではなく直前の圧縮ビューになっており、指示メッセージ込みの入力見積もりに基づき出力トークン予算がクランプされること、`StopReason.STOP` かつ非空テキスト以外（`LENGTH` / `ERROR` / 空応答 / `StreamError`）では履歴が変更されず中止されること、および Compaction・`/handoff` の全経路でストリームの `aclose()` が呼ばれることを自動テストで確認できる。
    - 既存の `version = 1` JSONL セッションが従来通り読み込めること、`version = 1` セッションを再開して新 Compaction を追記・再読込しても直近保持メッセージが維持されること、保持なしの新エントリも `"kept_from_entry_id": null` を出力し未解決／非 `UserMessage` ID 参照時は警告の上で保持なしにフォールバックし両キー欠落時はバリデーションエラーになること、`version < 1` および `version > 2`（例: `0`, `3`）の JSONL を読み込むと明示的な `ValueError` になること、ならびに新形式の `CompactionEntry` が旧 `first_kept_entry_id` 必須スキーマではバリデーションエラーになることを自動テストで確認できる。
    - `mise run check` がすべて通過する。

- **Phase 2 ([#40](https://github.com/satoaki-ooto/kon/issues/40)): パッシブ Prompt Prefix Cache の安定化とプロンプト整合**
  - **成果**:
    - Compaction と `/handoff` の要約リクエストが本ループと同一の `tools` 定義を維持して Prefix Cache を再利用し、初回が `stop_reason == TOOL_USE` または（`STOP` かつ空テキスト）だった場合のみ初回ストリームを閉じた後に `tools=None` へ1回フォールバックし、再試行後も `STOP` かつ非空テキストでなければ中止できる。
    - `/new`・`/clear`・`/handoff` 実行時にコンテキストが再読み込みされてシステムプロンプトが1回だけ生成され、`SessionHeader` に保存される値と `Agent` が送信する値が常に完全一致する。
    - システムプロンプトが静的パート（基本指示・ガイドライン・`AGENTS.md`・ソート済みスキル）と動的パート（Git コンテキスト・日付 `%A, %Y-%m-%d`・cwd）に分離され、Anthropic 系プロバイダでは静的パート末尾の `cache_control` により動的パート変化時も静的 Prefix Cache が維持される。
  - **確かめ方**:
    - 自動・手動 Compaction および `/handoff` 実行時にプロバイダの `stream()` へアクティブな `tools` 定義が渡されること、初回ストリームが `TOOL_USE`（前置きテキスト付きを含む）または（`STOP` かつ空テキスト）の場合に初回ストリームが `aclose()` された後に `tools=None` で1回再試行して `STOP` かつ非空の要約を取得すること、および `LENGTH` / `ERROR` や2回目の失敗時には再試行せず（または履歴を壊さず）失敗することを自動テストで確認できる。
    - セッション開始後に `AGENTS.md` や Git 状態が変化した状態で `/new`・`/clear`・`/handoff` のいずれを実行しても、新セッションの `SessionHeader.system_prompt` と `Agent.system_prompt` が単一生成された更新後の同一内容になり、それを `/resume` しても同一のシステムプロンプトが維持されることを自動テストで確認できる。
    - Anthropic（および Copilot-Anthropic）への送信ペイロードで `system` がサニタイズ済みの静的ブロック（`cache_control: {"type": "ephemeral"}` 付き）と動的ブロックに分かれており、現在日時が分単位時刻を含まない日付形式（`%A, %Y-%m-%d`）になっていること、スキル一覧がディレクトリ走査順に依存せず名前順に並んでいることを自動テストで確認できる。
    - `mise run check` がすべて通過する。
