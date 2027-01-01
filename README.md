# agentcore-launch-watch

Amazon Bedrock AgentCoreとBedrockの新機能の兆しを見つけて、メールで知らせるサーバーレスアプリです。AWSの公開情報を5分おきに集めて前回と比べ、新しいAPI・権限・リージョン・モデル・CloudFormationのリソースが増えていたら、BedrockのClaudeが日本語の要約を書いて送ります。

新機能は、発表の前にSDKのAPI定義やIAMの権限一覧に載ることが多いため、その変化を調べて発表より早く気づけるようにしています。

## 監視する情報源

リージョンに関係なく確認するのは次の情報源です。

- IAMのService Authorization Referenceに載る、AgentCore（bedrock-agentcore）とBedrock（bedrock）の操作名・条件キー・リソースの種類
- PyPIの最新botocoreに入っている、名前がbedrockで始まる全サービスのAPI定義（bedrock・bedrock-runtime・bedrock-agent・bedrock-agentcore・bedrock-data-automationなど。新しいサービスが増えたときも通知する）
- AgentCoreの開発者ガイドのリージョン表と更新履歴、Bedrockのユーザーガイドの更新履歴
- Systems Managerの公開パラメータ上のBedrock系サービス名と、Bedrockの提供リージョン
- What's New・AWS News Blog・Machine Learning BlogのRSSのうちAgentCore・Bedrock・Novaに触れた記事
- AgentCoreのSDK・starter toolkit・サンプル・Strands AgentsのGitHubリリースとPyPIのバージョン

次の項目はリージョンごとに確認します。対象のリージョンは設定で変えられ、既定は米国の4リージョンと東京・大阪です。

- Systems Managerの公開パラメータ上の提供有無
- エンドポイントのDNS
- CloudFormationのAWS::BedrockAgentCoreとAWS::Bedrockのリソースの種類
- 最新のAPI定義にあるList系操作のうち、引数なしで呼べるものを実行した結果
- Bedrockの基盤モデル、システム定義の推論プロファイル、OpenAI互換のMantleエンドポイントのモデル一覧

List系操作は、最新のbotocoreのAPI定義を読み込んで呼びます。Lambdaのboto3がまだ対応していない新しい操作も、API定義に載った時点から、どのリージョンで呼べるかを確認できます。

## 通知の仕組み

### 通知する差分

前回の結果だけでなく、過去に一度でも見つけた項目すべてと比べます。取得結果から一時的に消えた項目が戻ったときに、新着として通知しないためです。

次の差分は通知の対象外とし、S3のsuppressedに記録します。

- 削除やエンドポイントの消失
- 公開から24時間を超えた記事
- PyPIのバージョン番号とサンプル集のコミット
- 操作が新しく呼べるようになった場合を除く、状態の変化

### メールの内容

通知する差分があれば、Bedrockで日本語の要約を作り、SESでメールを送ります。要約の末尾には、直近7日の公式記事から差分に関係するものを選んで載せます。モデルが候補に無いURLを書いたときは、その行をコードで取り除きます。

メールはスマホのGmailで読みやすいよう、要点だけを載せます。「新機能」「モデル」「リージョン」「その他」の変化を合わせて6行までの表にし、公式の発表は3件まで並べます。要約の全文とリージョン別の表は、詳細ページで確認できます。

情報源を取得できなかったときは前回の値を使い、同じ情報源で3回続けて失敗したらメールで知らせます。

## 構成

```
EventBridge（5分おき）
    │
    ▼
Lambda（Python 3.13、最新の boto3 を同梱）
    ├── 公開情報の取得と各リージョンへの List 呼び出し
    ├── S3（前回の状態・差分・通知から外した差分）
    ├── Bedrock（差分の要約）
    ├── S3 の別バケット（詳細ページ、任意）
    └── SES（メール）
```

詳細ページを置くバケットを指定すると、差分ごとにリージョン別の表と図を載せたHTMLを保存し、メールにリンクを載せます。指定しなければ、メールに差分の原文を載せます。

## 必要なもの

- AWS CDKでデプロイできるAWSアカウント（cdk bootstrap済み）
- Node.js 20以降
- uv（Lambdaに同梱するboto3をarm64用に取得するため）
- SESで検証済みの差出人アドレスかドメイン。SESがサンドボックス内にあるなら、宛先のアドレスも検証が必要です
- 要約に使うBedrockのモデルへのアクセス

## デプロイ

依存パッケージをインストールします。

```bash
npm install
```

宛先と差出人を指定してデプロイします。デプロイ先のリージョンはAWS CLIのプロファイルの設定に従います。

```bash
npm run deploy -- -c mailTo=you@example.com -c mailFrom="AWS 新機能ウォッチャー <watch@example.com>"
```

初回は比べる相手が無いため、「見張りを始めました」というメールだけが届きます。2回目からは、差分があったときだけ届きます。

監視をやめるときはスタックを削除します。

```bash
npm run destroy
```

## 設定

cdk.jsonのcontextか、デプロイ時の`-c`で指定します。

| キー | 内容 | 既定 |
|---|---|---|
| mailTo | 通知の宛先 | なし（必須） |
| mailFrom | 差出人 | なし（必須） |
| sesRegion | SESの送信リージョン | デプロイ先のリージョン |
| modelId | 要約に使うモデル | global.anthropic.claude-opus-5-5 |
| regions | 監視するリージョン | 米国4つと東京・大阪 |
| intervalMinutes | 確認する間隔（分） | 5 |
| endDate | 監視を終える日付 | なし |
| reportBucket | 詳細ページを置く既存のバケット | なし |
| reportUrl | 詳細ページの配信URL | なし |
| reportPrefix | 詳細ページを保存するプレフィックス | agentcore-watch/ |

endDateはYYYY-MM-DDの形式で書きます。日本時間でこの日を過ぎると監視しなくなるので、イベントの会期中だけ使いたいときに指定してください。

reportBucketにはCloudFrontなどで配信している既存のバケットを指定します。このアプリは配信や閲覧制限を設定しないため、詳細ページを開ける人はバケット側で制限してください。

## 動作の確認

デプロイしたら、Lambdaを手動で実行して確認できます。関数名はデプロイの出力に表示されます。

```bash
aws lambda invoke --function-name <関数名> --cli-read-timeout 360 --payload '{}' --cli-binary-format raw-in-base64-out /dev/stdout
```

ペイロードを`{"test":true}`にすると、前回の状態の一部を古いものに書き換えて差分を作り、通知メールが届くかを確認できます。この場合のメールと詳細ページには「試験」と付きます。

Lambdaの予約同時実行数は1です。定期実行と重なると手動の実行はTooManyRequestsExceptionになるので、少し待ってから再実行してください。

## License

This project is licensed under the [Apache License 2.0](LICENSE).
