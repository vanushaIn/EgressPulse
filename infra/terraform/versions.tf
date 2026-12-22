terraform {
  required_version = ">= 1.6.0"

  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = ">= 0.120, < 1.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.6, < 4.0"
    }
  }

  # Remote state (recommended for shared environments). Create the bucket with
  # `terraform apply` first, then enable this backend and re-run `terraform init
  # -migrate-state`. The bucket is the same one declared in main.tf, or a
  # dedicated state bucket.
  #
  # backend "s3" {
  #   endpoints                    = "https://storage.yandexcloud.net"
  #   bucket                       = "egress-pulse-tfstate"
  #   key                          = "egress-pulse/terraform.tfstate"
  #   region                       = "ru-central1"
  #   skip_region_validation       = true
  #   skip_credentials_validation  = true
  #   skip_metadata_api_check      = true
  #   skip_requesting_account_id   = true
  #   force_path_style             = true
  #   # Credentials are read from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY.
  # }
}

provider "yandex" {
  cloud_id  = var.cloud_id
  folder_id = var.folder_id
  zone      = var.zone
  token     = var.yc_token
}
