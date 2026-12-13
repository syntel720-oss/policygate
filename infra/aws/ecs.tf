# -----------------------------------------------------------------------------
# Public Application Load Balancer -> Private ECS Fargate Service (2 AZs)
# -----------------------------------------------------------------------------
resource "aws_lb" "main" {
  name               = "${local.name_prefix}-alb"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id

  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "app" {
  name        = "${local.name_prefix}-tg"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  deregistration_delay = 15

  health_check {
    enabled             = true
    path                = "/health"
    protocol            = "HTTP"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
}

resource "aws_ecs_cluster" "main" {
  name = "${local.name_prefix}-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "app" {
  family                   = "${local.name_prefix}-gateway"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = tostring(var.task_cpu)
  memory                   = tostring(var.task_memory)
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "policygate"
      image     = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
      essential = true
      portMappings = [
        {
          containerPort = 8000
          hostPort      = 8000
          protocol      = "tcp"
        }
      ]
      environment = [
        { name = "APP_ENV", value = var.env },
        { name = "LOG_LEVEL", value = "INFO" },
        { name = "STORAGE_BACKEND", value = "aws" },
        { name = "AWS_REGION", value = var.region },
        { name = "DDB_TENANTS_TABLE", value = aws_dynamodb_table.tenants.name },
        { name = "DDB_QUOTAS_TABLE", value = aws_dynamodb_table.quotas.name },
        { name = "DDB_CACHE_TABLE", value = aws_dynamodb_table.cache.name },
        { name = "S3_AUDIT_BUCKET", value = aws_s3_bucket.audit.bucket },
        { name = "PROVIDER_MODE", value = var.provider_mode },
        { name = "PRIMARY_PROVIDER", value = var.primary_provider },
        { name = "SECONDARY_PROVIDER", value = var.secondary_provider },
        { name = "BEDROCK_REGION", value = var.region },
        { name = "ALLOW_CHAOS_HEADERS", value = var.allow_chaos_headers ? "true" : "false" },
      ]
      secrets = [
        {
          name      = "JWT_SECRET_KEY"
          valueFrom = "${aws_secretsmanager_secret.runtime.arn}:JWT_SECRET_KEY::"
        },
        {
          name      = "PLATFORM_ADMIN_KEY"
          valueFrom = "${aws_secretsmanager_secret.runtime.arn}:PLATFORM_ADMIN_KEY::"
        }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.ecs.name
          "awslogs-region"        = var.region
          "awslogs-stream-prefix" = "policygate"
        }
      }
      readonlyRootFilesystem = false
    }
  ])
}

resource "aws_ecs_service" "app" {
  name                               = "${local.name_prefix}-service"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.app.arn
  desired_count                      = var.desired_count
  launch_type                        = "FARGATE"
  health_check_grace_period_seconds  = 30
  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.ecs.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = "policygate"
    container_port   = 8000
  }

  depends_on = [aws_lb_listener.http]
}
