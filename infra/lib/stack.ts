import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps } from "aws-cdk-lib";
import { Construct } from "constructs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as path from "node:path";

export interface WatchConfig {
  /** 通知を受け取るメールアドレス */
  mailTo: string;
  /** 差出人。SES で検証済みのアドレスかドメインのもの。「表示名 <address>」の形も使える */
  mailFrom: string;
  /** SES の送信リージョン */
  sesRegion: string;
  /** 差分の要約に使う Bedrock のモデル ID */
  modelId: string;
  /** 見張るリージョン（カンマ区切り） */
  regions: string;
  /** 見張り間隔（分） */
  intervalMinutes: number;
  /** この日（YYYY-MM-DD、JST）を過ぎたら何もしなくなる。空なら止まらない */
  endDate: string;
  /** 詳細ページの置き場にする既存バケット。空なら詳細ページを作らず、差分の原文をメールに入れる */
  reportBucket: string;
  /** reportBucket の配信 URL（例：CloudFront のドメイン） */
  reportUrl: string;
  /** reportBucket の中の置き場 */
  reportPrefix: string;
}

// AgentCore と Bedrock のモデルの新しい動きを定期的に見張り、差分をメールで知らせる
export class WatchStack extends Stack {
  constructor(scope: Construct, id: string, cfg: WatchConfig, props?: StackProps) {
    super(scope, id, props);

    const bucket = new s3.Bucket(this, "State", {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    const fn = new lambda.Function(this, "Watch", {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.handler",
      code: lambda.Code.fromAsset(path.join(import.meta.dirname, "../../build")),
      timeout: Duration.minutes(4),
      memorySize: 1024,
      reservedConcurrentExecutions: 1,
      logGroup: new logs.LogGroup(this, "Logs", { retention: logs.RetentionDays.ONE_MONTH, removalPolicy: RemovalPolicy.DESTROY }),
      environment: {
        BUCKET: bucket.bucketName,
        MAIL_FROM: cfg.mailFrom,
        MAIL_TO: cfg.mailTo,
        SES_REGION: cfg.sesRegion,
        MODEL_ID: cfg.modelId,
        REGIONS: cfg.regions,
        END_DATE: cfg.endDate,
        REPORT_BUCKET: cfg.reportBucket,
        REPORT_URL: cfg.reportUrl,
        REPORT_PREFIX: cfg.reportPrefix,
      },
    });
    bucket.grantReadWrite(fn);
    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock-agentcore:List*", "cloudformation:ListTypes", "ssm:GetParametersByPath"],
      resources: ["*"],
    }));
    // Bedrock のモデル一覧：bedrock 側は List 系、Mantle 側は SigV4 で署名した GET /v1/models
    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:ListFoundationModels", "bedrock:ListInferenceProfiles", "bedrock-mantle:List*", "bedrock-mantle:Get*"],
      resources: ["*"],
    }));
    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      resources: ["arn:aws:bedrock:*::foundation-model/*", `arn:aws:bedrock:*:${this.account}:inference-profile/*`],
    }));
    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["ses:SendEmail"],
      resources: [`arn:aws:ses:${cfg.sesRegion}:${this.account}:identity/*`],
    }));

    if (cfg.reportBucket) {
      fn.addToRolePolicy(new iam.PolicyStatement({
        actions: ["s3:PutObject", "s3:GetObject"],
        resources: [`arn:aws:s3:::${cfg.reportBucket}/${cfg.reportPrefix}*`],
      }));
      fn.addToRolePolicy(new iam.PolicyStatement({
        actions: ["s3:ListBucket"],
        resources: [`arn:aws:s3:::${cfg.reportBucket}`],
        conditions: { StringLike: { "s3:prefix": [`${cfg.reportPrefix}*`] } },
      }));
    }

    new events.Rule(this, "Schedule", {
      schedule: events.Schedule.rate(Duration.minutes(cfg.intervalMinutes)),
      targets: [new targets.LambdaFunction(fn, { retryAttempts: 0 })],
    });

    new CfnOutput(this, "FunctionName", { value: fn.functionName });
    new CfnOutput(this, "StateBucket", { value: bucket.bucketName });
  }
}
