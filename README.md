# advent-notice

Qiita Advent Calendar や Atom/RSS の当日記事を Discord に通知するツール。**ドメイン、公開ポート、Discord Bot アカウントは不要**。外向きの HTTPS 通信だけで動きます。

| 環境 | 実装 | 状態の保存 |
| --- | --- | --- |
| Dokploy / Docker Compose | Rust バイナリのみ。Web サーバーや別ランタイム不要 | Compose の永続ボリューム |
| レンタルサーバー / cron | Python 3.10 以上の標準ライブラリだけ。常駐なし | ローカル SQLite ファイル |

同じフィード・Discord チャンネルには、どちらか **1方式だけ**使ってください。状態は環境間で共有されません。乗り換えは、旧環境を停止して翌日から開始するのが簡単です。

## 既定の動作

サンプルは ShibaLab の 2026 年 12 月 1〜25 日、JST。11:00 から 5 分間隔で取得し、記事があれば 12:00 以降に送信します。正午に記事がなければ監視を続け、たとえば 12:03 にフィードに載れば通常は 12:05 の確認で送ります。送信後はその日の外部アクセスを終了し、翌日の監視開始まで新規投稿をしません。終了時刻にも最後に 1 回確認します。当日中に通知できなかった場合、翌日 00:00 から翌日の送信時刻（既定 12:00 JST）まで、設定間隔で前日分を再確認します。締切の回では当日分を優先し、当日分が送信済み・送信中・成否不明なら前日分は送りません。前日より古い枠は自動では埋めません。最終日の枠も翌日まで対象です。

Qiita のカレンダーURLは自動で `/feed.atom` に変換します。フィードのカレンダー日番号がある場合はその枠を優先し、なければ記事の公開日時を設定タイムゾーンで判定します。一般の Atom/RSS では公開日時で判定し、編集日時だけの記事は再通知しません。対象日の複数記事が同時に見つかった場合は、公開日時が最も新しい 1 件を選びます。リンク先が Zenn・note などでも、Qiita のフィードに載っていれば通知できます。任意の HTML ページからの記事抽出は対象外です。 [Qiita の Atom フィード案内](https://help.qiita.com/ja/articles/qiita-adcal-view)

## 1. Docker / Dokploy

### Docker Compose

```sh
cp .env.example .env
chmod 600 .env
# .env の DISCORD_WEBHOOK_URL などを編集
docker compose run --rm notice --dry-run
docker compose up -d --build
docker compose logs -f notice
```

### Dokploy

1. 新規 **Docker Compose** サービスでこのリポジトリの `compose.yaml` を指定します。Compose の種類は通常の **Docker Compose**（Docker Stack ではない）を選びます。
2. Environment 欄へ `.env.example` の設定を貼り付け、日付・URL と Webhook URL を設定します。リポジトリには `.env` を入れません。
3. 1インスタンスで Deploy。Domains や Ports は設定しません。標準出力・標準エラーは Dokploy の Logs に出ます。

`notice-state` ボリュームは再デプロイ時も残します。日中に状態を消したり Compose プロジェクト名を変えたりすると同じ記事が再送されることがあります。 [Dokploy の Compose / 環境変数](https://docs.dokploy.com/docs/core/docker-compose)

## 2. レンタルサーバー / cron

Python 3.10 以上、`sqlite3`、タイムゾーンデータ、cron（ジョブスケジューラー）と外向き HTTPS が要件です。追加の Python パッケージは不要です。例えば `~/advent-notice` に `notice.py`、`scripts/cron.sh`、`.env.example` をアップロードします。**`public_html` の外**に置いてください。

```sh
cd ~/advent-notice
cp .env.example .env
chmod 600 .env
chmod +x scripts/cron.sh
python3 --version
# .env を編集
./scripts/cron.sh --dry-run
./scripts/cron.sh --check-config
```

crontab の例（サーバー側が毎分起動、実際の判定はアプリが `APP_TIMEZONE` で行います）：

```cron
* * * * * /bin/sh /home/ACCOUNT/advent-notice/scripts/cron.sh --once >> /home/ACCOUNT/advent-notice/cron.log 2>&1
```

管理画面式の場合はスケジュール欄に毎分、コマンド欄に `/bin/sh` から先を入力します。パスとアカウント名はサーバーに合わせます。標準の `python3` が古い場合はコマンドの前に `PYTHON_BIN=/path/to/python3.12` を指定してください。たとえば [ConoHa WING の公開FAQ](https://support.conoha.jp/wing/faq/website-q/website-setting-q/) に記載の Python 3.6 そのままでは動きません。使える Python を実機で確認し、3.10 以上がなければ Docker 方式を選んでください。

最短 5 分間隔のプランでは、5 分刻みで開始・送信・終了時刻と監視間隔をそろえます（例：終了は 23:55）。契約先が 12:00 JST の回を実行しない場合、12:00 ちょうどの送信はできません。

## 設定

| 変数 | 内容 | サンプル |
| --- | --- | --- |
| `SOURCE_URL` | Qiita のカレンダー URL、または Atom/RSS URL | `https://qiita.com/advent-calendar/2026/shibalab` |
| `FEED_URL` | 明示的にフィードを上書きするときだけ使用 | 未設定 |
| `ACTIVE_START_DATE` / `ACTIVE_END_DATE` | 稼働期間。両端を含む | `2026-12-01` / `2026-12-25` |
| `APP_TIMEZONE` | IANA タイムゾーン | `Asia/Tokyo` |
| `CRON_START_TIME` / `CRON_END_TIME` | その日の確認時間帯 | `11:00` / `23:59` |
| `SEND_TIME` | 送信を許可する最初の時刻 | `12:00` |
| `POLL_INTERVAL_MINUTES` | 開始時刻からの確認間隔（1〜180 分） | `5` |
| `DISCORD_WEBHOOK_URL` | Discord の HTTPS Webhook URL。秘密情報 | 要設定 |
| `DISCORD_ROLE_ID` | 許可するメンションのロール ID。空ならメンションなし。サンプルでは設定時のみ先頭に表示 | 未設定 |
| `DAILY_HEADLINES_JSON` | 日付別の1行目を設定するJSON（キーは `YYYY-MM-DD`） | [全25日分のサンプル](.env.example) |
| `DISCORD_PAYLOAD_JSON` | 通知の JSON。未設定時は日付・タイトル・URL | 下記参照 |
| `HTTP_TIMEOUT_SECONDS` | リクエストのタイムアウト（1〜30 秒） | `12` |
| `STATE_DIR` | 状態の保存先 | Compose は `/data` 固定、cron は `./state` |

時間は `開始 <= 送信 <= 終了`、同日内の 24 時間表記です。通知テンプレートは 1 行の JSON オブジェクトを `.env` のシングルクォートで囲みます。改行は JSON の `\n` を使います。

```dotenv
DISCORD_PAYLOAD_JSON='{"content":"{{role_mention}} 本日の記事が公開されました！","embeds":[{"title":"{{title}}","url":"{{url}}","description":"執筆：{{author}}\n日付：{{date}}","color":5612800}]}'
```

置換可能な値：`{{title}}`、`{{url}}`、`{{author}}`、`{{date}}`、`{{day}}`、`{{published}}`、`{{feed_title}}`、`{{source_url}}`、`{{feed_url}}`、`{{role_id}}`、`{{role_mention}}`、`{{role_mention_line}}`、`{{daily_headline}}`。JSON を解析してから置換するので、記事タイトル中の引用符で JSON が壊れません。メンションは設定したロールだけに制限します。実際に通知されるかは Discord 側のロールとチャンネルの権限・通知設定も確認してください。 [Discord Webhook 仕様](https://docs.discord.com/developers/resources/webhook#execute-webhook)

ShibaLab の設定例では、ロールメンション（ロール ID を設定した場合のみ）、日替わりの1行目、`🎄ShibaLab Advent Calendar 2026🎄 dayN`、記事タイトル、URL の順に表示します。`{{role_mention_line}}` はロール ID がなければ改行も付けません。`{{daily_headline}}` は記事に対応する日付の文面を使い、該当する設定がなければ `YYYY-MM-DD` に戻ります。別のカレンダーで使う場合はテンプレートと日付別の文面を置き換えてください。

## 動作確認・復旧

- `--dry-run` はフィードを読むだけで、Discord への送信も状態の変更もしません。`--dry-run --date YYYY-MM-DD` で、フィード上に残っている指定日の記事と通知 JSON をプレビューできます。
- 送信前に予約を書き、Discord の `wait=true` に対する HTTP 200 を送信成功とします。429 は指定待ち時間の後に再確認。タイムアウト・5xx・途中停止など結果が不明な場合は、重複メンションを避けるため同日の自動再送を止めます。設定エラーなどの 4xx も自動連投しません。
- ログが `sending`・`uncertain`・`rejected` で止まった場合は、Discord に既に届いていないことを確認し、原因を修正して一時停止した状態でのみ `docker compose run --rm notice --reset-date YYYY-MM-DD` または `./scripts/cron.sh --reset-date YYYY-MM-DD`。再開後、対象日のウィンドウ内、または翌日の送信時刻までの次回確認で再試行できます。Discord に手動投稿した場合は Bot に送信済みと伝わらないため、自動確認が残っている間は二重投稿に注意してください。
- テスト：`python3 -m unittest discover -s tests -v` ／ `cargo test --locked --manifest-path rust/Cargo.toml`。共通の Atom/RSS サンプルを使い、実際の Discord には送信しません。
