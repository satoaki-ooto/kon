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
- **キャッシュ効率の改善**: コンテキスト最大時に走る Compaction / Handoff リクエストで会話履歴の Prefix Cache がそのままヒットし、さらにシステムプロンプトの静的領域（基本指示・ガイドライン・`AGENTS.md`・スキル一覧）が `git status` 変化やセッション再作成を跨いで再利用可能になる。

# やること

- **反復要約（Iterative Summarization）と `/handoff` の圧縮ビュー対応**: 全生ログではなく「現在の圧縮後ビュー（前回の要約＋保持メッセージ＋新規メッセージ）」を入力として要約・引き継ぎプロンプトを生成する。
- **直近コンテキスト保持（`keep_recent_tokens`）**: `[compaction] keep_recent_tokens = 20000` を設定に追加し、プロバイダのメッセージ整合性制約（ツール呼び出しと結果のペア等）を壊さない `UserMessage` 境界で直近メッセージを保持する。
- **セッションスキーマ `version = 2` の導入と明示的バージョン検証**: 旧バージョンの `kon` が新しい圧縮セッションを不完全な文脈のまま黙って再開することを防ぐため、セッションバージョンを `2` に引き上げるとともに、読み込み時のバージョン上限検証を導入する。
- **要約・Handoff 時の `tools` 維持と異常系フォールバック**: 本ループと同一のツール定義を渡して Prefix Cache を維持し、モデルが誤ってツール呼び出しのみを返して要約テキストが空になった場合は `tools=None` で1回だけ再試行する（それでも空なら中止して生履歴を保護する）。
- **システムプロンプトのライフサイクル整合と静的／動的ブロック分離**:
  - `/clear`・`/handoff` 時に `/new` と同様、コンテキストを再読み込みして `Agent` と新セッションヘッダのシステムプロンプトを最新状態で一致させる。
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
    Config2["Config (+ keep_recent_tokens = 20000)"] --> Compaction2["Compaction (反復要約 + カット探索 + 空応答1回再試行)"]
    Session2["Session (v2 + version上限検証 / UserMessage境界の保持ビュー)"]
    PromptBuilder["SystemPrompt (静的パート + 動的パート分離 / skills決定順)"]
    Runtime2["ConversationRuntime (/new, /clear, /handoff で再読込・統一)"] --> PromptBuilder
    PromptBuilder --> Session2
    PromptBuilder --> Agent2["Agent Loop"]
    Agent2 -->|"圧縮ビュー + tools + 構造化 prompt"| Provider2["LLM Provider (静的 system 境界 + 履歴境界 cache_control)"]
    Compaction2 -->|"カット前圧縮ビュー + 同一 tools"| Provider2
    Handoff2["Handoff (空応答1回再試行)"] -->|"圧縮ビュー + 同一 tools"| Provider2
    Session2 --> Agent2
    Session2 --> Compaction2
    Session2 --> Handoff2
  end
```

### データの流れ(動的)

#### 1. 反復 Compaction と `tools` 付き Prefix Cache 再利用・フォールバック

```mermaid
sequenceDiagram
  participant AgentLoop as Agent / Runtime
  participant Sess as Session (v2)
  participant Comp as Compaction
  participant LLM as LLM Provider

  AgentLoop->>Sess: 現在の圧縮ビュー（前回要約 + 保持分 + 新規履歴）を取得
  AgentLoop->>Comp: overflow 検知または /compact 実行
  Comp->>Comp: 末尾から UserMessage 境界を逆順探索 (keep_recent_tokens <= min(設定値, usable * 30%))
  Comp->>LLM: カット前ビュー + 要約指示 (新規 or 更新) + 本ループと同一 tools
  Note over Comp,LLM: tools と system が一致するため既存の Prefix Cache がヒット
  alt 要約テキストが返却された場合
    LLM-->>Comp: 要約テキスト
  else tool_use のみ等でテキストが空だった場合
    LLM-->>Comp: 空テキスト (tool_use 等)
    Comp->>LLM: tools=None にフォールバックして1回だけ再要約
    LLM-->>Comp: 要約テキスト（ここでも空なら aborted として中止・生履歴保護）
  end
  Comp->>Sess: CompactionEntry (kept_from_entry_id) を追記
  Note over Sess: 次ターン以降の圧縮ビュー = 要約ペア + kept_from_entry_id 以降の履歴
```

#### 2. `/clear`・`/handoff` 時のプロンプト整合と静的 Prefix 再利用

```mermaid
sequenceDiagram
  participant Usr as User
  participant Runtime as ConversationRuntime
  participant Prompt as Context / Prompt Builder
  participant Sess as New Session (v2)
  participant LLM as LLM Provider

  Usr->>Runtime: /clear または /handoff 実行
  Runtime->>Prompt: コンテキスト再読込 (AGENTS.md, sorted skills, 最新 git, 日付 %A, %Y-%m-%d)
  Prompt-->>Runtime: 最新の構造化 SystemPrompt (静的パート + 動的パート)
  Runtime->>Sess: SessionHeader に最新 SystemPrompt を保存
  Runtime->>Runtime: Agent の SystemPrompt も同じ最新値に更新
  Runtime->>LLM: 静的パート(cache_control) + 動的パート + メッセージ送信
  Note over Runtime,LLM: git status が変わっていても tools + 静的パートまでの Prefix Cache が再利用される
```

# 詳細設計

## コンポーネントと契約

### 1. セッション永続化（`Session` バージョン 2 契約）

- 新規作成するセッションヘッダのバージョンを `2` とする。
- `Session` 読み込み時にヘッダバージョンの検証を行う。受理するのはバージョン `1` と `2` のみとし、`3` 以上の未知バージョンや不正値は明示的なエラーを送出して読み込みを拒否する。
- バージョン `2` の `CompactionEntry` は、直近保持の先頭エントリを表す nullable な識別子（例: `kept_from_entry_id: str | None`）を持ち、旧バージョンで必須文字列だった `first_kept_entry_id` フィールドは出力しない。
  - これにより、バージョン検証を持たない既存の旧 `kon`（v1 実装）で v2 の圧縮済みセッションを開いた場合でも、必須フィールド欠落によるバリデーションエラーで確実に停止し、「直近保持メッセージだけが抜け落ちた中途半端な文脈」で黙って再開される事故を防ぐ。
  - 新しい `kon` が既存のバージョン `1` セッションを読み込んだ場合は、旧 `CompactionEntry` をすべて「直近保持なし（圧縮エントリ以降のみ保持）」として従来通り安全に復元する。

### 2. カットポイント探索と反復要約（`Compaction` / `Handoff` / `Config`）

- **設定契約**: `[compaction]` に `keep_recent_tokens = 20000`（0 以上の整数）を追加する。
  - 実効保持上限は `min(keep_recent_tokens, usable_context_window * 0.30)` とし、さらに「システムプロンプト＋ツール定義＋要約見込み＋保持範囲＋続行メッセージ」が `usable_context_window` に収まるようクランプする。これにより、圧縮直後の次ターンが即座に再 overflow する事態を防ぐ。
  - `keep_recent_tokens = 0` の場合、または 1 ユーザーターン内の単一巨大ツールループで条件を満たす `UserMessage` 境界が存在しない場合は、保持なし（`kept_from_entry_id = None`）にフォールバックする。
- **カット境界の不変条件**: 保持範囲の先頭は必ず **`UserMessage` エントリ** とする。これにより、全プロバイダで 400 エラーの原因となる「孤立した `tool_result` / `function_call_output`」「署名付き `thinking` / `redacted_thinking` や `reasoning` アイテムの分断」「要約アシスタント直後の連続アシスタントロール」を構造的に排除する。
- **トークン見積もり**: 個別メッセージにはトークン実測値がないため、`文字数 / 4`（画像コンテンツは固定トークン見積もり）をベースに、同一圧縮区間内に実測 `usage` を持つ `AssistantMessage` が存在する場合は `直近実測コンテキストトークン数 / 現ビュー全体の文字数見積もり`（下限 `1.0`）で保守側に較正する。
- **反復要約と Handoff 入力**:
  - Compaction は `all_messages` ではなく、現在の圧縮ビューのうちカットポイントより前のメッセージ列のみを要約対象にする。対象範囲に前回の要約ペアが含まれる場合は、「既存要約を更新・統合する」旨を明示した更新用プロンプトを使用し、出力トークン予算もカット前入力見積もりに基づいてクランプする。
  - `/handoff` も `all_messages` ではなく現在の圧縮ビュー全体を入力とする。

### 3. Prefix Cache の維持とシステムプロンプト構造化

- **要約・Handoff での `tools` 維持**: Compaction と `/handoff` の LLM ストリーム呼び出しに、アクティブな `Agent` と同じ `tools` 定義を渡す。`tool_choice: none` はプロバイダ側のメッセージキャッシュを無効化するため指定せず、プロンプト内で「ツールを呼び出さずプレーンテキストの要約のみを出力すること」を指示する。万一モデルがテキストを出力せずツール呼び出しのみを返した場合は、`tools=None` で1回だけ再実行し、それでも空テキストであればエラー中止して既存の履歴を保護する。
- **システムプロンプトの静的／動的分割**:
  - 静的パート: 基本プロンプト、有効ツールのガイドライン、`AGENTS.md` 群、スキル一覧（OS のディレクトリ走査順に依存しないようスキル名で決定的にソート）。
  - 動的パート: Git コンテキスト（有効時）、現在日付（時刻を落とした `%A, %Y-%m-%d` 形式）、カレントワーキングディレクトリ。
  - 単一文字列を必要とするプロバイダ（OpenAI 系）やセッションヘッダ保存用には両パートを結合した決定的な文字列を用い、先頭に静的パート・末尾に動的パートを配置することで自動 Prefix Cache の一致長を最大化する。Anthropic Messages API 系プロバイダでは `system` を2つのテキストブロックとして渡し、静的パートのブロック末尾に `cache_control` ブレークポイントを置くことで、`git status` や日付が変わっても `tools + 静的パート` 全体のキャッシュがヒットするようにする（互換経路を含む安全性のため、全パートでサロゲート除去を統一する）。
- **`/clear`・`/handoff` 時のプロンプト再読込と統一**: `/new` と同様にプロジェクトコンテキストを再読み込みして最新のシステムプロンプトを構築し、新セッションの `SessionHeader` とメモリ上の `Agent` の双方に同じ値を設定する。`/resume` 時は保存済みのセッションヘッダのシステムプロンプトをそのまま復元する。

## 重要な設計判断とトレードオフ

| 検討した論点 | 決定事項 | 考慮したシナリオ(なぜ避けたか / 許容したか) | 見直しの条件 |
| :--- | :--- | :--- | :--- |
| セッション JSONL のスキーマ互換とバージョン管理 | `SESSION_VERSION` を `2` に引き上げて読み込み時のバージョン上限検証を導入し、v2 の `CompactionEntry` は旧必須キーを外した新フィールド（`kept_from_entry_id: str \| None`）とする（新 `kon` は v1・v2 の両方を読める） | バージョン `1` のまま追加フラグだけで表現すると、古い `kon` で新セッションを `/resume` した際にエラーにならず、直近保持メッセージだけが黙って欠落した中途半端な文脈で再開されてしまうシナリオを避けた | セッションスキーマにさらなる破壊的変更（ツリー分岐メタデータの刷新等）が必要になったとき |
| 直近保持トークン数（`keep_recent_tokens`）の公開とカット境界 | `[compaction] keep_recent_tokens = 20000` を設定公開（有効ウィンドウの 30% 上限クランプ、`0` で全要約）し、カット境界は `UserMessage` 直前のみに限定する | ツールループ途中の `AssistantMessage` で切断すると、孤立 `tool_result` や思考ブロック制約違反でプロバイダ API が 400 エラーを返すシナリオを構造的に防いだ。1ターン内で巨大ツール出力が続くケースは保持なしフォールバックを許容する | 1回のユーザー指示だけで数十回のツール呼び出しを行う自律長大ターンが主流になり、ターン内分割（split-turn）なしでは保持が常に 0 になる実害が確認されたとき |
| `/handoff` の入力ソース | Compaction と同じ段階（Phase 1）で `/handoff` の入力も全生ログから「現在の圧縮ビュー」へ変更する | Compaction だけ反復対応しても、圧縮済みセッションで `/handoff` を実行した瞬間に全生ログ再送で 400 エラーになる同根の破綻シナリオを同時に解消するため | `/handoff` に生ログ全文からの再抽出オプションが別途求められたとき |
| 要約・Handoff 時の `tools` 付与とモデルが `tool_use` を返した際の異常系 | 本ループと同じ `tools` を渡して Prefix Cache を維持し、要約テキストが空（`tool_use` のみ等）だった場合は `tools=None` で1回だけ再試行、それでも空なら中止して生履歴を保護する | 空の要約でセッション履歴を上書きして文脈を破壊するシナリオを防ぎつつ、まれなモデル逸脱時だけ1回分のキャッシュミスを許容して圧縮を完走させるバランスを採った | 特定モデルで `tools` 付き要約が恒常的に `tool_use` を返して毎回2回呼び出し（レイテンシ倍増）が発生する場合（モデル別の最初から `tools=None` への分岐を検討） |
| `/clear`・`/handoff` 時のシステムプロンプト更新方針 | `/new` と同様にコンテキストを再読み込みし、`Agent` と新セッションヘッダの双方を最新のシステムプロンプトに揃える | 古いプロンプトを引き継ぐとセッション中に編集した `AGENTS.md` や最新の Git 状態が `/clear`・`/handoff` 後に反映されないシナリオを避けた。動的パート変化によるキャッシュ無効化は静的／動的ブロック分離で吸収する | コンテキスト再読み込み（ファイル I/O や `git status` 実行）のレイテンシが大規模モノレポで体感遅延になったとき |
| アクティブな Cache Warming（keepalive）と Extended Cache TTL 設定の扱い | 両方とも今回は導入せず、設定変更を伴わないパッシブな Prefix Cache 安定化のみを実装する | Copilot / Codex 等の枠・サブスク課金でのリクエスト浪費、非 adaptive 思考モデルでの API エラー、TUI 非同期排他の複雑化を避けた。5〜60分の離席コストもまずは副作用ゼロのパッシブ施策の効果を見極める | 直結 Anthropic API プロバイダを追加したとき、または Azure AI Foundry 等の従量課金経路で5分以上の離席による cache write 再課金が実測コストの主因になったとき（まず `1h` Extended TTL の opt-in 設定から再検討する） |
| 段階分割と実行順序 | Phase 1（Compaction 完全化）と Phase 2（Prefix Cache 安定化）の2段階に分け、直列に実装・統合する | 両段階とも要約・Handoff・ランタイム境界に触れるため、並列ブランチで同時変更してマージ競合や振る舞いの食い違いを起こすリスクを避けた | Phase 1 が main にマージされた時点で Phase 2 を開始する |

## 変更の段階

1 Phase = 1 Issue = 1 OpenSpec change として、以下の順序で直列に進める。

- **Phase 1 ([#39](https://github.com/satoaki-ooto/kon/issues/39)): 反復 Compaction・直近コンテキスト保持・セッション v2 契約の確立**
  - **成果**:
    - `[compaction] keep_recent_tokens = 20000`（有効ウィンドウの 30% 上限クランプ、`0` で全要約）により、`UserMessage` 境界を保ったまま直近のやり取りを圧縮後も保持できる。
    - 同一セッションで複数回の Compaction および圧縮後の `/handoff` を実行しても、全生ログ再送によるコンテキスト上限超過を起こさず反復要約・引き継ぎができる。
    - 新規セッションは `version = 2` で保存され、v1 セッションの後方互換読み込みを維持しつつ、未知の将来バージョン（`version > 2`）や旧 v1 実装での v2 圧縮セッション誤読込が明示エラーで防止される。
  - **確かめ方**:
    - 複数ターン＋ツール呼び出しを含むセッションで1回目の Compaction 実行後、`Session.messages` に要約ペアに加えて `keep_recent_tokens` 予算内の直近 `UserMessage` 以降のターン（対応する `AssistantMessage` / `ToolResultMessage` ペアを欠損なく含む）が保持されていることを自動テストで確認できる。
    - `keep_recent_tokens = 0` のとき、および単一ターンが保持上限を超えるときに、孤立した `ToolResultMessage` を残さず保持なしにフォールバックすることを自動テストで確認できる。
    - 1回目の Compaction 後にさらに履歴を積んで2回目の自動／手動 Compaction および `/handoff` を実行した際、LLM に渡される要約入力が全生ログではなく直前の圧縮ビュー（前回要約＋差分）になっており、コンテキスト上限内に収まることを自動テストで確認できる。
    - 既存の `version = 1` JSONL セッションがエラーなく従来通り読み込めること、`version = 3` の JSONL を読み込むと明示的な `ValueError` になること、および v2 の `CompactionEntry` が旧 `first_kept_entry_id` 必須スキーマではバリデーションエラーになることを自動テストで確認できる。
    - `mise run check` がすべて通過する。

- **Phase 2 ([#40](https://github.com/satoaki-ooto/kon/issues/40)): パッシブ Prompt Prefix Cache の安定化とプロンプト整合**
  - **成果**:
    - Compaction と `/handoff` の要約リクエストが本ループと同一の `tools` 定義を維持して Prefix Cache を再利用し、万一モデルが空テキスト（`tool_use` のみ等）を返した場合は `tools=None` への1回フォールバックで安全に回復または中止できる。
    - `/clear` と `/handoff` 実行時にコンテキストが再読み込みされ、`SessionHeader` に保存されるシステムプロンプトと `Agent` が送信するシステムプロンプトが常に一致する。
    - システムプロンプトが静的パート（基本指示・ガイドライン・`AGENTS.md`・ソート済みスキル）と動的パート（Git コンテキスト・日付 `%A, %Y-%m-%d`・cwd）に分離され、Anthropic 系プロバイダでは静的パート末尾の `cache_control` により動的パート変化時も静的 Prefix Cache が維持される。
  - **確かめ方**:
    - 自動・手動 Compaction および `/handoff` 実行時にプロバイダの `stream()` へアクティブな `tools` 定義が渡されること、および初回ストリームがテキストを返さず `tool_use` のみを返した場合に `tools=None` で1回再試行して要約を取得する（2回目も空なら履歴を壊さず失敗する）ことを自動テストで確認できる。
    - セッション開始後に `AGENTS.md` や Git 状態が変化した状態で `/clear` または `/handoff` を実行すると、新セッションの `SessionHeader.system_prompt` と `Agent.system_prompt` が両方とも更新後の同一内容になり、それを `/resume` しても同一のシステムプロンプトが維持されることを自動テストで確認できる。
    - Anthropic（および Copilot-Anthropic）への送信ペイロードで `system` が静的ブロック（`cache_control: {"type": "ephemeral"}` 付き）と動的ブロックに分かれており、現在日時が分単位時刻を含まない日付形式（`%A, %Y-%m-%d`）になっていること、スキル一覧がディレクトリ走査順に依存せず名前順に並んでいることを自動テストで確認できる。
    - `mise run check` がすべて通過する。
