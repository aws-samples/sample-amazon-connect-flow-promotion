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

output "start_command_examples" {
  description = "How to promote: start an execution with the variables that select what ships."
  value = {
    for k, p in aws_codepipeline.promote : k => join(" ", [
      "aws codepipeline start-pipeline-execution --region ${local.region} --name ${p.name}",
      "--variables name=RESOURCES,value='Main IVR,Greeting module' name=CHANGE_ID,value=CHG0001",
    ])
  }
}
