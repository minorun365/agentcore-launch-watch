import { App } from "aws-cdk-lib";
import { WatchStack } from "../lib/stack";

const app = new App();
const ctx = (key: string, fallback = "") => String(app.node.tryGetContext(key) ?? fallback);

const mailTo = ctx("mailTo");
const mailFrom = ctx("mailFrom");
if (!mailTo || !mailFrom) {
  throw new Error("cdk.json の context か -c で mailTo と mailFrom を指定してください");
}

new WatchStack(app, ctx("stackName", "AgentcoreLaunchWatch"), {
  mailTo,
  mailFrom,
  sesRegion: ctx("sesRegion", process.env.CDK_DEFAULT_REGION ?? "us-west-2"),
  modelId: ctx("modelId", "global.anthropic.claude-opus-5-5"),
  regions: ctx("regions", "us-east-1,us-east-2,us-west-1,us-west-2,ap-northeast-1,ap-northeast-3"),
  intervalMinutes: Number(ctx("intervalMinutes", "5")),
  endDate: ctx("endDate"),
  reportBucket: ctx("reportBucket"),
  reportUrl: ctx("reportUrl"),
  reportPrefix: ctx("reportPrefix", "agentcore-watch/"),
}, {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION ?? "us-west-2" },
});
