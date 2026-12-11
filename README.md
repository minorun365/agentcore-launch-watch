# agentcore-launch-watch

agentcore-launch-watch は、Amazon Bedrock AgentCore を中心に、Bedrock 全般（モデル・API・権限・CloudFormation）について、新機能の兆しを定期的に見張るサーバーレスアプリです。AWS の公開情報を5分おきに集めて前回と比べ、新しい API・権限・リージョン・モデルが現れたら、Bedrock の Claude が日本語で要約してメールで知らせます。新機能は発表の前に SDK の API 定義や IAM の権限一覧へ先に出ることが多いため、発表より早く気づくことを狙っています。

## 見張る情報源

全体では次の情報源を見ます。

- IAM の Service Authorization Reference に載る、AgentCore（bedrock-agentcore）と Bedrock（bedrock）の操作名・条件キー・リソースの種類
- PyPI の最新 botocore に入っている、名前が bedrock で始まる全サービスの API 定義（bedrock・bedrock-runtime・bedrock-agent・bedrock-agentcore・bedrock-data-automation など。新しく出たサービスも知らせる）
- AgentCore の開発者ガイドのリージョン表と更新履歴、Bedrock のユーザーガイドの更新履歴
- Systems Manager の公開パラメータ上の Bedrock 系サービス名と、Bedrock の提供リージョン
- What's New・AWS News Blog・Machine Learning Blog の RSS のうち AgentCore・Bedrock・Nova に触れた記事
- AgentCore の SDK・starter toolkit・サンプル・Strands Agents の GitHub リリースと PyPI のバージョン

リージョンごとには次の項目を比べます。リージョンは設定で変えられ、既定は米国の4リージョンと東京・大阪です。

- Systems Manager の公開パラメータ上の提供有無
- エンドポイントの DNS
- CloudFormation の AWS::BedrockAgentCore と AWS::Bedrock のリソースの種類
- 最新の API 定義にある、引数なしで呼べる List 系操作を実際に呼んだ結果
- Bedrock の基盤モデル、システム定義の推論プロファイル、OpenAI 互換の Mantle エンドポイントのモデル一覧

List 系操作は最新の botocore の API 定義をそのまま読み込んで呼びます。Lambda に入っている boto3 がまだ知らない新しい操作も、API 定義に出た時点からどのリージョンで呼べるかを確かめられます。

## 通知の仕組み

差分は「これまでに一度でも見た物の集合」と比べます。取得の揺れで一時的に消えて戻った物を新着と見なさないためです。新機能の兆しと言えない差分は通知から外し、S3 の suppressed に記録します。外す差分は次のとおりです。

- 削除やエンドポイントの消失
- 公開から24時間を超えた記事
- PyPI の版番号とサンプル集のコミット
- 「呼べるようになった」以外の状態の変化

通知する差分があれば、Bedrock で日本語の要約を作り、SES でメールを送ります。要約の末尾には直近7日の公式記事から差分に関係するものを選んで載せます。モデルが候補に無い URL を書いた行はコードで取り除くため、作り話のリンクは届きません。

メールはスマホの Gmail で読む前提で、要点だけに絞ります（`lambda/mailview.py`）。白地のテキストを土台に、見出しとリード文の下へ「新機能」「モデル」「リージョン」「その他」の変化を細い罫線の表で並べ（全体で6行まで、各項目は最初の1文だけ）、公式の発表も3件までの表にします。推測の文や「差分に〜はありません」のような中身の無い項目は載せず、要約の全文とリージョン別の表は詳細ページに任せます。Gmail では `<style>` を当てにできないため、表とインラインの style だけで組んでいます。

情報源の取得に失敗した回は前回の値を引き継ぎ、同じ情報源が3回続けて失敗したときはその旨をメールで知らせます。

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

詳細ページを置くバケットを指定すると、差分ごとにリージョン別の表と図を載せた HTML を書き込み、メールにそのリンクを入れます。指定しなければ、メールに差分の原文を入れます。

## 必要なもの

- AWS CDK でデプロイできる AWS アカウント（cdk bootstrap 済み）
- Node.js 20 以降
- uv（Lambda に同梱する boto3 を arm64 用に取得するため）
- SES で検証済みの差出人アドレスかドメイン。SES がサンドボックスのままなら、宛先のアドレスも検証が必要です
- 要約に使う Bedrock のモデルへのアクセス

## デプロイ

依存パッケージを入れます。

```bash
npm install
```

宛先と差出人を指定してデプロイします。デプロイ先のリージョンは AWS CLI のプロファイルの設定に従います。

```bash
npm run deploy -- -c mailTo=you@example.com -c mailFrom="AWS 新機能ウォッチャー <watch@example.com>"
```

初回の実行では前回の状態が無いため、「見張りを始めました」のメールだけが届きます。2回目以降は、差分があったときだけメールが届きます。

止めるときはスタックを削除します。

```bash
npm run destroy
```

## 設定

cdk.json の context か、デプロイ時の `-c` で指定します。

| キー | 内容 | 既定 |
|---|---|---|
| mailTo | 通知の宛先 | なし（必須） |
| mailFrom | 差出人 | なし（必須） |
| sesRegion | SES の送信リージョン | デプロイ先のリージョン |
| modelId | 要約に使うモデル | global.anthropic.claude-opus-5-5 |
| regions | 見張るリージョン | 米国4つと東京・大阪 |
| intervalMinutes | 見張る間隔（分） | 5 |
| endDate | この日を過ぎたら何もしなくなる日付 | なし |
| reportBucket | 詳細ページを置く既存のバケット | なし |
| reportUrl | 詳細ページの配信 URL | なし |
| reportPrefix | 詳細ページの置き場 | agentcore-watch/ |

endDate は YYYY-MM-DD の形で、日本時間で判定します。イベントの会期中だけ見張りたいときに使います。

reportBucket には CloudFront などで配信している既存のバケットを指定します。配信と閲覧の制限はこのアプリでは作らないので、詳細ページを誰が開けるかはバケット側の設定で決めてください。

## 動作の確認

デプロイ後、Lambda を手で1回呼べます。関数名はデプロイの出力に出ます。

```bash
aws lambda invoke --function-name <関数名> --cli-read-timeout 360 --payload '{}' --cli-binary-format raw-in-base64-out /dev/stdout
```

ペイロードを `{"test":true}` にすると、前回の状態の一部をわざと古くして差分を起こし、通知メールが届くかを試せます。この場合のメールと詳細ページには「試験」と付きます。

Lambda は予約同時実行数を1にしているため、定期実行と重なると手動の呼び出しは TooManyRequestsException になります。少し待ってから呼び直してください。

## License

This project is licensed under the [Apache License 2.0](LICENSE).
