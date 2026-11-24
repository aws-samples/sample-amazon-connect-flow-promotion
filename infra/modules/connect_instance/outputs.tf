# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

output "instance_id" {
  description = "Connect instance ID."
  value       = aws_connect_instance.this.id
}

output "instance_arn" {
  description = "Connect instance ARN."
  value       = aws_connect_instance.this.arn
}

output "instance_alias" {
  description = "Connect instance alias."
  value       = aws_connect_instance.this.instance_alias
}
