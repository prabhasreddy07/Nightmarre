# CloudBite — Next-Gen Online Food Delivery Platform

A full-stack online food delivery web application built with **Python Flask**, **Boto3**, **HTML/CSS/JavaScript**, and designed for **Amazon EC2**, **Amazon DynamoDB**, **AWS IAM**, and **Amazon SNS**.

It runs seamlessly in two modes:
- **AWS Connected Mode**: Automatically activates when an IAM role / instance profile (or local AWS profile/SSO session) and DynamoDB tables are reachable.
- **Local Demo Mode**: Automatically activates when AWS is not configured locally, persisting restaurants, menus, orders, and simulated SNS notifications to `local_demo_data.json` with zero setup or static keys required.

---

## Project Structure

```text
Next-Gen_Online_Food_Delivery_Platform/
├── app.py                  # Complete Flask backend (single file)
├── requirements.txt        # Python dependencies (Flask, Boto3, Gunicorn)
├── .env.example            # Optional environment variable template
├── .gitignore              # Git ignore rules
├── README.md               # Architecture & AWS EC2 deployment guide
├── templates/
│   ├── index.html          # Main landing page, restaurant discovery & hero
│   ├── restaurant.html     # Dedicated restaurant menu & customization view
│   ├── orders.html         # Live order tracking timeline & SNS feed
│   └── admin.html          # Operations console (CRUD + SNS diagnostics)
└── static/
    ├── css/style.css       # Modern responsive design system
    ├── js/script.js        # Frontend API client, cart, checkout & CRUD UI
    └── images/             # High-resolution culinary imagery
```

---

## Quick Start (Local Execution)

```bash
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000).

---

## Features Implemented

- **Restaurant Discovery & Smart Search**: Browse restaurants with instant search across cuisines, dishes, and tags, category pills, open-now toggle, and sorting by rating, delivery time, or fee.
- **Dedicated Menu Pages**: Filter dishes by category, vegetarian-only toggle, spice indicator, bestseller badges, and dish search.
- **Persistent Cart & Checkout Flow**: Add/remove items, enforce single-restaurant cart integrity, validate promo codes (`CLOUDBITE20`, `WELCOME100`, `FREESHIP`, `AWSLAUNCH`), server-side price & GST calculation, tip selection, and multiple payment modes (UPI, Card, Wallet, Cash on Delivery).
- **Live Order Tracking**: Step-by-step order lifecycle (`PLACED → CONFIRMED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` or `CANCELLED`) with status history timeline and one-click cancellation when eligible.
- **Amazon SNS Event Pipeline**: Every order creation, status update, cancellation, and admin diagnostic alert publishes a structured JSON + human-readable notification to SNS (or records a simulated SNS event locally).
- **Operations & Admin Console (`/admin`)**: Full CRUD for restaurants and menu items, live order status management, KPI dashboard, SNS notification log, diagnostic test alert sender, and local demo data reset.

---

## AWS Architecture & Security

**Zero Static Credentials**: CloudBite never reads or stores static access keys or secret keys. All AWS SDK calls use Boto3's default credential provider chain — on EC2, attach an **IAM Instance Profile** following least-privilege access.

### 1. Amazon DynamoDB Table Schemas

Create these three tables in `ap-south-1` (On-Demand billing recommended):

| Table Name | Environment Variable | Partition Key | Sort Key |
|---|---|---|---|
| `ProjectRestaurants` | `FOOD_RESTAURANTS_TABLE` | `restaurant_id` (`S`) | — |
| `ProjectMenu` | `FOOD_MENU_TABLE` | `restaurant_id` (`S`) | `item_id` (`S`) |
| `ProjectOrders` | `FOOD_ORDERS_TABLE` | `order_id` (`S`) | — |

AWS CLI table creation commands:

```bash
aws dynamodb create-table \
  --region ap-south-1 \
  --table-name ProjectRestaurants \
  --attribute-definitions AttributeName=restaurant_id,AttributeType=S \
  --key-schema AttributeName=restaurant_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table \
  --region ap-south-1 \
  --table-name ProjectMenu \
  --attribute-definitions AttributeName=restaurant_id,AttributeType=S AttributeName=item_id,AttributeType=S \
  --key-schema AttributeName=restaurant_id,KeyType=HASH AttributeName=item_id,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table \
  --region ap-south-1 \
  --table-name ProjectOrders \
  --attribute-definitions AttributeName=order_id,AttributeType=S \
  --key-schema AttributeName=order_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST
```

> On first startup against empty DynamoDB tables, `app.py` automatically seeds sample restaurants, menus, and orders.

### 2. Amazon SNS Topic Configuration

```bash
aws sns create-topic --region ap-south-1 --name cloudbite-order-events
```

Subscribe an email or SMS endpoint to receive live order confirmations and status alerts:

```bash
aws sns subscribe \
  --region ap-south-1 \
  --topic-arn arn:aws:sns:ap-south-1:<ACCOUNT_ID>:cloudbite-order-events \
  --protocol email \
  --notification-endpoint your-email@example.com
```

### 3. AWS IAM Least-Privilege Policy

Attach this inline/managed policy to an EC2 IAM Role (`CloudBiteEC2Role`), then attach that role as the EC2 instance profile:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "CloudBiteDynamoDBAccess",
      "Effect": "Allow",
      "Action": [
        "dynamodb:DescribeTable",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:Query",
        "dynamodb:Scan"
      ],
      "Resource": [
        "arn:aws:dynamodb:ap-south-1:<ACCOUNT_ID>:table/ProjectRestaurants",
        "arn:aws:dynamodb:ap-south-1:<ACCOUNT_ID>:table/ProjectMenu",
        "arn:aws:dynamodb:ap-south-1:<ACCOUNT_ID>:table/ProjectOrders"
      ]
    },
    {
      "Sid": "CloudBiteSNSPublish",
      "Effect": "Allow",
      "Action": [
        "sns:Publish"
      ],
      "Resource": "arn:aws:sns:ap-south-1:<ACCOUNT_ID>:cloudbite-order-events"
    },
    {
      "Sid": "CloudBiteCallerIdentity",
      "Effect": "Allow",
      "Action": [
        "sts:GetCallerIdentity"
      ],
      "Resource": "*"
    }
  ]
}
```

### 4. EC2 Security Group Requirements

| Type | Protocol | Port | Source | Purpose |
|---|---|---|---|---|
| SSH | TCP | `22` | Your IP `/32` | Administrative SSH access |
| HTTP | TCP | `80` | `0.0.0.0/0` | Public web traffic (via Nginx reverse proxy) |
| HTTPS | TCP | `443` | `0.0.0.0/0` | TLS traffic (optional with ACM/Let's Encrypt) |
| Custom TCP | TCP | `5000` | Your IP `/32` | Optional direct Flask/Gunicorn testing only |

### 5. Amazon EC2 Deployment & Gunicorn Commands (Amazon Linux 2023 / Ubuntu)

```bash
# 1. Install Python & Git (Amazon Linux 2023)
sudo dnf update -y
sudo dnf install -y python3 python3-pip git

# 2. Clone project & setup virtual environment
cd /opt
sudo mkdir -p cloudbite && sudo chown $USER:$USER cloudbite
# Copy project files into /opt/cloudbite
cd /opt/cloudbite
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 3. Export runtime environment variables (no static keys!)
export AWS_REGION=ap-south-1
export FOOD_RESTAURANTS_TABLE=ProjectRestaurants
export FOOD_MENU_TABLE=ProjectMenu
export FOOD_ORDERS_TABLE=ProjectOrders
export SNS_TOPIC_ARN=arn:aws:sns:ap-south-1:<ACCOUNT_ID>:cloudbite-order-events

# 4. Run with Gunicorn
gunicorn --workers 3 --bind 0.0.0.0:5000 --timeout 60 --access-logfile - app:app
```

#### Optional `systemd` Service (`/etc/systemd/system/cloudbite.service`)

```ini
[Unit]
Description=CloudBite Food Delivery Flask App
After=network.target

[Service]
User=ec2-user
WorkingDirectory=/opt/cloudbite
Environment="AWS_REGION=ap-south-1"
Environment="FOOD_RESTAURANTS_TABLE=ProjectRestaurants"
Environment="FOOD_MENU_TABLE=ProjectMenu"
Environment="FOOD_ORDERS_TABLE=ProjectOrders"
Environment="SNS_TOPIC_ARN=arn:aws:sns:ap-south-1:<ACCOUNT_ID>:cloudbite-order-events"
ExecStart=/opt/cloudbite/.venv/bin/gunicorn --workers 3 --bind 127.0.0.1:5000 app:app
Restart=always

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cloudbite
sudo systemctl status cloudbite
```

---

## REST API Reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/health` | System mode (`AWS` / `LOCAL_DEMO`), region, tables, SNS status |
| `GET` | `/api/stats` | Dashboard KPIs (restaurants, orders, revenue, notifications) |
| `GET` | `/api/restaurants` | List & filter restaurants (`q`, `cuisine`, `featured`, `open_only`, `sort`) |
| `GET` | `/api/restaurants/<id>` | Restaurant details + menu |
| `POST` | `/api/restaurants` | Create a new restaurant |
| `PUT` | `/api/restaurants/<id>` | Update restaurant details |
| `DELETE` | `/api/restaurants/<id>` | Delete restaurant & its menu items |
| `GET` | `/api/menu` | Search & filter all dishes across restaurants |
| `GET` | `/api/restaurants/<id>/menu` | List & filter dishes for a restaurant |
| `POST` | `/api/restaurants/<id>/menu` | Add a menu item |
| `PUT` | `/api/restaurants/<id>/menu/<item_id>` | Update a menu item |
| `DELETE` | `/api/restaurants/<id>/menu/<item_id>` | Delete a menu item |
| `POST` | `/api/promos/validate` | Validate promo code discount |
| `GET` | `/api/orders` | List orders (`status`, `q`) |
| `GET` | `/api/orders/<order_id>` | Order detail + status timeline + SNS events |
| `POST` | `/api/orders` | Place order (server-side price calculation + SNS event) |
| `PATCH` | `/api/orders/<order_id>/status` | Transition order status + publish SNS event |
| `POST` | `/api/orders/<order_id>/cancel` | Cancel eligible order + publish SNS event |
| `DELETE` | `/api/orders/<order_id>` | Remove order record |
| `GET` | `/api/notifications` | View recent SNS / simulated notification log |
| `POST` | `/api/notifications/test` | Send diagnostic SNS / simulated notification |
| `POST` | `/api/demo/reset` | Reset local demo data to defaults (`LOCAL_DEMO` only) |
