# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

output "source_connect_instance_id" {
  description = "Source (exported) Connect instance ID."
  value       = local.source_instance_id
}

output "connect_access_url" {
  description = "Console URL of the created instance (null when an existing instance is used)."
  value       = var.create_connect_instance ? "https://${module.connect_source[0].instance_alias}.my.connect.aws" : null
}

output "export_bucket" {
  description = "Export bucket (exporter output, importer input)."
  value       = aws_s3_bucket.exports.bucket
}

output "exporter_function_name" {
  description = "Exporter Lambda."
  value       = module.exporter.function_name
}

output "exporter_role_arn" {
  description = "Exporter execution role."
  value       = module.exporter.role_arn
}

output "exporter_dlq_arn" {
  description = "DLQ for failed async exporter invocations."
  value       = module.exporter.dlq_arn
}

output "bitbucket_secret_name" {
  description = "Secrets Manager secret to populate with the Bitbucket credentials (null when Git is disabled)."
  value       = var.bitbucket.enabled ? local.bitbucket_secret_name : null
}

output "destination_stack_inputs" {
  description = "Values to put in the destination stack's terraform.tfvars so it finds this bucket."
  value = {
    source_env         = var.source_env
    source_account_id  = local.account_id
    source_region      = local.region
    export_bucket_name = aws_s3_bucket.exports.bucket
    export_prefix      = var.export_prefix
    archive_root       = var.archive_root
  }
}

output "repo_name" {
  description = "CodeCommit repository holding the exported flows (null when CodeCommit is disabled)."
  value       = var.enable_codecommit ? local.repo_name : null
}

output "repo_clone_url_grc" {
  description = "git clone URL for the repository using git-remote-codecommit (null when disabled)."
  value       = var.enable_codecommit ? "codecommit::${local.region}://${local.repo_name}" : null
}
