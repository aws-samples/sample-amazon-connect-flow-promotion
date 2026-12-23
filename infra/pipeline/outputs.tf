# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

output "pipelines" {
  description = "Promotion pipeline per environment."
  value       = { for k, p in aws_codepipeline.promote : k => p.name }
}

output "codebuild_role_arns" {
  description = "Build role per environment (the principal each destination's promotion role trusts)."
  value       = { for k, r in aws_iam_role.codebuild : k => r.arn }
}

output "approver_policy_arns" {
  description = "Managed policy per environment with an Approve stage: attach it to the people / roles who approve promotions to that environment (approve or reject only that pipeline's Approve action, read its plan)."
  value       = { for k, p in aws_iam_policy.approver : k => p.arn }
}

output "promotions_table" {
  description = "DynamoDB table recording the template (sha256), commit, change and approver last promoted to each environment; promote_after order gates read it."
  value       = aws_dynamodb_table.promotions.name
}

output "start_command_examples" {
  description = "How to promote: start an execution with the variables that select what ships."
  value = {
    for k, p in aws_codepipeline.promote : k => join(" ", [
      "aws codepipeline start-pipeline-execution --region ${local.region} --name ${p.name}",
      "--variables name=RESOURCES,value='Main IVR,Greeting module' name=CHANGE_ID,value=CHG0001",
    ])
  }
}

output "release_command_examples" {
  description = "How to promote a release manifest (releases/<name>.json) pinned to one commit, so every environment gets exactly the same templates."
  value = {
    for k, p in aws_codepipeline.promote : k => join(" ", [
      "aws codepipeline start-pipeline-execution --region ${local.region} --name ${p.name}",
      "--source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<commit sha>",
      "--variables name=RELEASE,value=<release name>",
    ])
  }
}
