#!/usr/bin/env python3
"""Build one AWS Context graph per LiveSQLBench database.

Needs only the AWS CLI (after `aws login`), psql, Docker and Python 3.10+. Every step
first checks what exists, so a rerun continues where the last one stopped.

    python3 aws_context/setup.py                          # everything, all 18 databases
    python3 aws_context/setup.py solar_panel_large        # everything, one database
    python3 aws_context/setup.py --steps verify           # only check the graphs

Steps, in order (see docs/aws-context.md for why each one exists):

    cluster     Aurora PostgreSQL cluster, network rules, IAM roles (once per account)
    load        schema, column comments and rows into Aurora
    catalog     Glue crawler, then column descriptions (cut at 255 characters)
    context     AWS Context connection and Agent Context; waits for the graph
    dictionary  uploads every column meaning in full as a data dictionary
    enrich      adds what is still missing: full descriptions and foreign keys
    verify      compares the live graph with schema.sql and the column meanings

`aws_context/create_access.sh` then makes the key the benchmark containers use.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
AURORA_FILES = ROOT / "data/aurora"
OUT = ROOT / "data/aws_context"

DATABASES = [
    "archeology_scan_large",
    "cross_border_large",
    "cybermarket_pattern_large",
    "disaster_relief_large",
    "exchange_traded_funds_large",
    "fake_account_large",
    "labor_certification_applications_large",
    "mental_healths_large",
    "museum_artifact_large",
    "organ_transplant_large",
    "planets_data_large",
    "polar_equipment_large",
    "residential_data_large",
    "reverse_logistics_large",
    "robot_fault_prediction_large",
    "solar_panel_large",
    "sports_events_large",
    "virtual_idol_large",
]
STEPS = ["cluster", "load", "catalog", "context", "dictionary", "enrich", "verify"]

REGION = os.environ.get("AWS_REGION", "us-east-1")
CLUSTER = os.environ.get("AURORA_CLUSTER", "livesqlbench-ctx")
ENGINE_VERSION = "17.11"
DB_USER = "dbadmin"
SECURITY_GROUP = "livesqlbench-sg"
CRAWLER_ROLE = "AWSGlueServiceRole-livesqlbench"
INGESTION_ROLE = "livesqlbench-context-ingestion"

GLUE_DESCRIPTION_LIMIT = 255
# AWS Context allows 2,048 characters per value. Leave room for the pointer line.
DESCRIPTION_LIMIT = 1900

Json = dict[str, Any]
Column = tuple[str, str]
# (table, columns, referenced table, referenced columns), all lower case
ForeignKey = tuple[str, tuple[str, ...], str, tuple[str, ...]]


# --- AWS CLI -----------------------------------------------------------------


class AwsError(Exception):
    pass


def aws(service: str, command: str, /, *flags: str, **params: Any) -> Json:
    """Run one AWS CLI command. Parameters go through a private temporary file, so
    secrets and long values never appear in the process list."""
    args = ["aws", service, command, "--region", REGION, "--output", "json", *flags]
    with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
        if params:
            json.dump(params, file)
            file.flush()
            args += ["--cli-input-json", f"file://{file.name}"]
        for attempt in range(6):
            result = subprocess.run(args, capture_output=True, text=True)
            if result.returncode == 0:
                return json.loads(result.stdout) if result.stdout.strip() else {}
            if not re.search(r"Throttl|TooManyRequests|ServiceUnavailable", result.stderr):
                break
            time.sleep(2**attempt)
    raise AwsError(" ".join(result.stderr.split()))


def exists(error: str, service: str, command: str, /, **params: Any) -> Json | None:
    """The command's result, or None if it fails with the given not-found error."""
    try:
        return aws(service, command, **params)
    except AwsError as exc:
        if error in str(exc):
            return None
        raise


def wait_for(what: str, check: Any, minutes: int, every: int = 20) -> Any:
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(every)
    raise AwsError(f"Gave up waiting for {what} after {minutes} minutes")


_print_lock = threading.Lock()


def log(db: str, message: str) -> None:
    with _print_lock:
        print(f"{time.strftime('%H:%M:%S')} {db}: {message}", flush=True)


_account: str | None = None


def account() -> str:
    global _account
    if _account is None:
        _account = aws("sts", "get-caller-identity")["Account"]
    return _account


# --- cluster -----------------------------------------------------------------


def setup_cluster() -> None:
    aws("glue", "put-catalog-discovery", Mode="OPTED_IN")  # Glue must send its catalog on
    setup_roles()
    vpc = aws("ec2", "describe-vpcs", Filters=[{"Name": "is-default", "Values": ["true"]}])
    if not vpc["Vpcs"]:
        raise AwsError(f"{REGION} has no default VPC")
    vpc_id = vpc["Vpcs"][0]["VpcId"]
    group = setup_security_group(vpc_id)
    setup_s3_endpoint(vpc_id)
    if exists("DBClusterNotFound", "rds", "describe-db-clusters", DBClusterIdentifier=CLUSTER) is None:
        log(CLUSTER, "creating the Aurora cluster (about 10 minutes)")
        password = os.environ.get("AURORA_PASSWORD") or secrets.token_urlsafe(18)
        created = aws(
            "rds",
            "create-db-cluster",
            DBClusterIdentifier=CLUSTER,
            Engine="aurora-postgresql",
            EngineVersion=ENGINE_VERSION,
            MasterUsername=DB_USER,
            MasterUserPassword=password,
            VpcSecurityGroupIds=[group],
            StorageEncrypted=True,
            ServerlessV2ScalingConfiguration={"MinCapacity": 0.5, "MaxCapacity": 8},
        )["DBCluster"]
        save_password(created["Endpoint"], password)
    instance = f"{CLUSTER}-1"
    if exists("DBInstanceNotFound", "rds", "describe-db-instances", DBInstanceIdentifier=instance) is None:
        aws(
            "rds",
            "create-db-instance",
            DBInstanceIdentifier=instance,
            DBClusterIdentifier=CLUSTER,
            DBInstanceClass="db.serverless",
            Engine="aurora-postgresql",
            PubliclyAccessible=True,
        )
    aws("rds", "wait", "db-instance-available", "--db-instance-identifier", instance)
    log(CLUSTER, f"ready at {endpoint()}")


def setup_roles() -> None:
    def role(name: str, trust: Json) -> None:
        if exists("NoSuchEntity", "iam", "get-role", RoleName=name) is None:
            aws("iam", "create-role", RoleName=name, AssumeRolePolicyDocument=json.dumps(trust))
            time.sleep(15)  # new roles take a few seconds to become usable

    assume = {"Effect": "Allow", "Principal": {"Service": "glue.amazonaws.com"}, "Action": "sts:AssumeRole"}
    role(CRAWLER_ROLE, {"Version": "2012-10-17", "Statement": [assume]})
    aws(
        "iam",
        "attach-role-policy",
        RoleName=CRAWLER_ROLE,
        PolicyArn="arn:aws:iam::aws:policy/service-role/AWSGlueServiceRole",
    )

    glue = f"arn:aws:glue:{REGION}:{account()}"
    catalogs = [f"{glue}:catalog", f"{glue}:catalog/*"]
    condition = {
        "StringEquals": {"aws:SourceAccount": account()},
        "ArnLike": {"aws:SourceArn": catalogs},
    }
    role(INGESTION_ROLE, {"Version": "2012-10-17", "Statement": [{**assume, "Condition": condition}]})
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "context:IngestAgentContext",
                "Resource": "*",
                "Condition": {
                    "ArnLike": {"context:SourceArn": catalogs},
                    "StringEquals": {"aws:ResourceAccount": "${aws:PrincipalAccount}"},
                },
            },
            {"Effect": "Allow", "Action": "glue:SendMetadata", "Resource": f"{glue}:catalog"},
        ],
    }
    aws(
        "iam",
        "put-role-policy",
        RoleName=INGESTION_ROLE,
        PolicyName="send-glue-metadata",
        PolicyDocument=json.dumps(policy),
    )


def setup_security_group(vpc_id: str) -> str:
    filters = [
        {"Name": "group-name", "Values": [SECURITY_GROUP]},
        {"Name": "vpc-id", "Values": [vpc_id]},
    ]
    found = aws("ec2", "describe-security-groups", Filters=filters)["SecurityGroups"]
    if found:
        return found[0]["GroupId"]
    group = aws(
        "ec2",
        "create-security-group",
        GroupName=SECURITY_GROUP,
        Description="LiveSQLBench Aurora",
        VpcId=vpc_id,
    )["GroupId"]
    aws(
        "ec2",
        "authorize-security-group-ingress",
        GroupId=group,
        IpPermissions=[
            # psql from anywhere
            {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
            # Glue crawlers require a rule that lets the group talk to itself
            {"IpProtocol": "tcp", "FromPort": 0, "ToPort": 65535, "UserIdGroupPairs": [{"GroupId": group}]},
        ],
    )
    return group


def setup_s3_endpoint(vpc_id: str) -> None:
    """Crawlers run inside the VPC and need a route to S3."""
    service = f"com.amazonaws.{REGION}.s3"
    filters = [
        {"Name": "vpc-id", "Values": [vpc_id]},
        {"Name": "service-name", "Values": [service]},
    ]
    if aws("ec2", "describe-vpc-endpoints", Filters=filters)["VpcEndpoints"]:
        return
    tables = aws("ec2", "describe-route-tables", Filters=filters[:1])["RouteTables"]
    aws(
        "ec2",
        "create-vpc-endpoint",
        VpcId=vpc_id,
        ServiceName=service,
        RouteTableIds=[table["RouteTableId"] for table in tables],
    )


def save_password(host: str, password: str) -> None:
    pgpass = Path.home() / ".pgpass"
    pgpass.touch(mode=0o600)
    with pgpass.open("a") as file:
        file.write(f"{host}:5432:*:{DB_USER}:{password}\n")


def read_password(host: str) -> str:
    for line in (Path.home() / ".pgpass").read_text().splitlines():
        if line.startswith(f"{host}:5432:"):
            return line.split(":", 4)[4]
    raise AwsError(f"~/.pgpass has no line for {host}")


def endpoint() -> str:
    return aws("rds", "describe-db-clusters", DBClusterIdentifier=CLUSTER)["DBClusters"][0]["Endpoint"]


# --- load --------------------------------------------------------------------


def step_load(db: str) -> None:
    if not (AURORA_FILES / db / "schema.sql").is_file():
        run_script(db, sys.executable, str(HERE / "export_schema.py"), db)
    run_script(db, str(HERE / "load_schema.sh"), db)
    run_script(db, str(HERE / "load_rows.sh"), db)


def run_script(db: str, *args: str) -> None:
    env = {**os.environ, "PGHOST": endpoint(), "PGUSER": DB_USER}
    result = subprocess.run(args, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise AwsError(f"{Path(args[0]).name} failed:\n{result.stdout[-1500:]}{result.stderr[-1500:]}")
    log(db, (result.stdout.strip().splitlines() or [""])[-1])


# --- what the graph should contain -------------------------------------------


def table_prefix(db: str) -> str:
    return f"{db}_public_"  # how the crawler names tables


def meanings(db: str) -> dict[Column, str]:
    """Full description of every column, with lower-case names as in Glue."""
    merged: dict[Column, list[tuple[str, str]]] = defaultdict(list)
    with (AURORA_FILES / db / "dictionary.csv").open(newline="") as file:
        for row in csv.DictReader(file):
            key = (row["table_name"].lower(), row["column_name"].lower())
            merged[key].append((row["column_name"], row["description"]))
    # Two columns can differ only by case. Glue merges them, so describe both.
    return {
        key: found[0][1] if len(found) == 1 else "\n".join(f'"{name}": {text}' for name, text in found)
        for key, found in merged.items()
    }


def foreign_keys(db: str) -> set[ForeignKey]:
    name = r'("[^"]+"|\w+)'
    pattern = (
        rf"ALTER TABLE ONLY public\.{name}\s+ADD CONSTRAINT {name} "
        rf"FOREIGN KEY \(([^)]*)\) REFERENCES public\.{name}\(([^)]*)\)"
    )
    sql = (AURORA_FILES / db / "schema.sql").read_text()

    def names(text: str) -> tuple[str, ...]:
        return tuple(part.strip().strip('"').lower() for part in text.split(","))

    found = re.findall(pattern, sql)
    if len(found) != sql.count(" FOREIGN KEY "):
        raise AwsError(f"Read {len(found)} of {sql.count(' FOREIGN KEY ')} foreign keys in schema.sql")
    return {(names(t)[0], names(cols), names(ref)[0], names(refs)) for t, _, cols, ref, refs in found}


def same_text(a: str, b: str) -> bool:
    return a.split() == b.split()


# --- catalog -----------------------------------------------------------------


def glue_tables(db: str) -> list[Json]:
    return aws("glue", "get-tables", DatabaseName=db)["TableList"]


def step_catalog(db: str) -> None:
    wanted = {table_prefix(db) + table for table, _ in meanings(db)}
    if exists("EntityNotFound", "glue", "get-database", Name=db) is None:
        aws("glue", "create-database", DatabaseInput={"Name": db})
    # A second crawl would remove the descriptions, so crawl only once.
    if not wanted <= {table["Name"] for table in glue_tables(db)}:
        crawl(db)
        if missing := wanted - {table["Name"] for table in glue_tables(db)}:
            raise AwsError(f"The crawler did not find {sorted(missing)}")
    write_glue_descriptions(db)


def crawl(db: str) -> None:
    name = f"livesqlbench-{db.replace('_', '-')}"
    host = endpoint()
    instance = aws("rds", "describe-db-instances", DBInstanceIdentifier=f"{CLUSTER}-1")["DBInstances"][0]
    subnet = next(
        s["SubnetIdentifier"]
        for s in instance["DBSubnetGroup"]["Subnets"]
        if s["SubnetAvailabilityZone"]["Name"] == instance["AvailabilityZone"]
    )
    if exists("EntityNotFound", "glue", "get-connection", Name=name, HidePassword=True) is None:
        aws(
            "glue",
            "create-connection",
            ConnectionInput={
                "Name": name,
                "ConnectionType": "JDBC",
                "ConnectionProperties": {
                    "JDBC_CONNECTION_URL": f"jdbc:postgresql://{host}:5432/{db}",
                    "JDBC_ENFORCE_SSL": "false",
                    "USERNAME": DB_USER,
                    "PASSWORD": read_password(host),
                },
                "PhysicalConnectionRequirements": {
                    "SubnetId": subnet,
                    "SecurityGroupIdList": [g["VpcSecurityGroupId"] for g in instance["VpcSecurityGroups"]],
                    "AvailabilityZone": instance["AvailabilityZone"],
                },
            },
        )
    if exists("EntityNotFound", "glue", "get-crawler", Name=name) is None:
        aws(
            "glue",
            "create-crawler",
            Name=name,
            Role=CRAWLER_ROLE,
            DatabaseName=db,
            Targets={"JdbcTargets": [{"ConnectionName": name, "Path": f"{db}/public/%"}]},
        )
    if aws("glue", "get-crawler", Name=name)["Crawler"]["State"] == "READY":
        log(db, "crawling")
        aws("glue", "start-crawler", Name=name)

    def finished() -> Json | None:
        crawler = aws("glue", "get-crawler", Name=name)["Crawler"]
        return crawler.get("LastCrawl") if crawler["State"] == "READY" else None

    last = wait_for("the crawler", finished, minutes=30)
    if last["Status"] != "SUCCEEDED":
        raise AwsError(f"Crawl failed: {last.get('ErrorMessage', last)}")


def table_input(table: Json) -> Json:
    keep = ["Name", "Description", "Owner", "Retention", "StorageDescriptor", "PartitionKeys", "TableType", "Parameters"]
    return {key: table[key] for key in keep if key in table}


def glue_description(text: str) -> str:
    text = " ".join(text.split())
    limit = GLUE_DESCRIPTION_LIMIT
    return text if len(text) <= limit else text[: limit - 3] + "..."


def write_glue_descriptions(db: str) -> None:
    described = meanings(db)
    written = 0
    for table in glue_tables(db):
        name = table["Name"].removeprefix(table_prefix(db))
        changed = False
        for column in table["StorageDescriptor"]["Columns"]:
            text = glue_description(described.get((name, column["Name"].lower()), ""))
            if text and column.get("Comment") != text:
                column["Comment"] = text
                changed = True
        if changed:
            aws("glue", "update-table", DatabaseName=db, TableInput=table_input(table))
            written += 1
    log(db, f"descriptions written to {written} Glue tables")


# --- context -----------------------------------------------------------------


def find_connection(db: str) -> str | None:
    for item in aws("context", "list-connections")["items"]:
        for selector in item.get("scope", {}).get("selectors", []):
            if {"level": "glueDatabase", "id": db} in selector["path"]:
                return item["arn"]
    return None


def find_agent_context(db: str) -> str | None:
    """The ID of the Agent Context that reads this Glue database."""
    connection = find_connection(db)
    if connection is None:
        return None
    for item in aws("context", "list-agent-contexts")["items"]:
        detail = aws("context", "get-agent-context", agentContextId=item["id"])
        if any(m["connectionId"] == connection for m in detail["connectionMappings"]):
            return item["id"]
    return None


def step_context(db: str) -> None:
    name = f"livesqlbench-{db.replace('_', '-')}"
    connection = find_connection(db)
    if connection is None:
        path = [{"level": "glueService", "id": "GLUE"}, {"level": "glueDatabase", "id": db}]
        connection = aws(
            "context",
            "create-connection",
            name=name,
            dataSource={
                "type": "GLUE_DATA_CATALOG",
                "location": {"arn": f"arn:aws:glue:{REGION}:{account()}:catalog"},
            },
            scope={"selectors": [{"path": path}]},
            ingestionConfig={"roleArn": f"arn:aws:iam::{account()}:role/{INGESTION_ROLE}"},
        )["arn"]
    context = find_agent_context(db)
    if context is None:
        ontology = f"arn:aws:context:{REGION}::ontology/data"
        context = aws(
            "context",
            "create-agent-context",
            name=name,
            connectionMappings=[
                {"connectionId": connection, "ontologyMappings": [{"ontologyId": ontology}]}
            ],
        )["id"]
        log(db, f"created Agent Context {context}")
    graph = Graph(db, context)
    wait_for(
        "the Agent Context",
        lambda: aws("context", "get-agent-context", agentContextId=context)["status"] == "ACTIVE",
        minutes=30,
    )
    wait_for_columns(graph)


def wait_for_columns(graph: Graph) -> None:
    """Wait until every Glue column is in the graph.

    AWS sometimes drops a few tables on the first pass. Saving a table again in
    Glue, unchanged, makes AWS resend it.
    """
    db = graph.db
    missing = {
        table["Name"]: {column["Name"] for column in table["StorageDescriptor"]["Columns"]}
        for table in glue_tables(db)
    }
    total, progress = len(missing), time.monotonic()
    deadline = progress + 90 * 60
    while True:
        before = len(missing)
        for name in list(missing):
            if missing[name] <= set(graph.columns(name.removeprefix(table_prefix(db)))):
                del missing[name]
        if not missing:
            log(db, f"all {total} tables are in the graph")
            return
        if len(missing) < before:
            progress = time.monotonic()
            log(db, f"{total - len(missing)} of {total} tables are in the graph")
        if time.monotonic() > deadline:
            raise AwsError(f"Tables never reached the graph: {sorted(missing)}")
        if time.monotonic() - progress > 15 * 60:
            log(db, f"no progress for 15 minutes, resending {len(missing)} tables")
            for table in glue_tables(db):
                if table["Name"] in missing:
                    aws("glue", "update-table", DatabaseName=db, TableInput=table_input(table))
            progress = time.monotonic()
        time.sleep(45)


class Graph:
    """Reads and changes one Agent Context."""

    def __init__(self, db: str, context: str | None = None) -> None:
        self.db = db
        found = context or find_agent_context(db)
        if found is None:
            raise AwsError("No Agent Context yet: run the context step first")
        self.id = found

    def call(self, command: str, *flags: str, **params: Any) -> Json:
        return aws("context", command, *flags, agentContextId=self.id, **params)

    def table_id(self, table: str) -> str:
        arn = f"arn:aws:glue:{REGION}:{account()}:table/{self.db}/{table_prefix(self.db)}{table}"
        return "glueTable:" + quote(arn, safe="")

    def table_name(self, node_id: str) -> str:
        return unquote(node_id).split(table_prefix(self.db), 1)[-1]

    def neighbors(self, table: str, depth: int = 1) -> list[Json]:
        items: list[Json] = []
        page: Json = {}
        while True:
            result = self.call(
                "traverse-agent-context",
                nodeId=self.table_id(table),
                traversalStrategy={"direction": "OUTGOING", "maxDepth": depth},
                maxResults=1000,
                **page,
            )
            items += result["items"]
            if not result.get("nextToken"):
                return items
            page = {"nextToken": result["nextToken"]}

    def columns(self, table: str) -> dict[str, Json]:
        """Column name -> {"id": node ID, "description": text}."""
        try:
            items = self.neighbors(table)
        except AwsError as exc:
            if "NotFound" in str(exc):  # the table has not been ingested yet
                return {}
            raise
        return {
            item["properties"]["name"]["stringValue"]: {
                "id": item["nodeId"],
                "description": item["properties"].get("description", {}).get("stringValue", ""),
            }
            for item in items
            if item["nodeId"].startswith("glueColumn:")
        }

    def joins(self, table: str, depth: int = 1) -> dict[ForeignKey, str]:
        """Joins that start at this table, with the edge type that holds each one.

        A table's join to itself only shows up at depth 2.
        """
        found: dict[ForeignKey, str] = {}
        for item in self.neighbors(table, depth):
            for edge in item["pathEdges"]:
                if edge["edgeId"]["from"] != self.table_id(table):
                    continue
                kind = edge["properties"]["edgeType"]["stringValue"].split("::")[-1]
                target = self.table_name(edge["edgeId"]["to"])
                if kind == "DECLARED_JOINS_TO":
                    for key in json.loads(edge["properties"]["foreignKeysJson"]["stringValue"]):
                        columns, refs = tuple(key["columns"]), tuple(key["referencedColumns"])
                        found[(table, columns, target, refs)] = kind
                elif kind == "JOINS_TO":
                    sides = []
                    for side in ("sourceJoinKeys", "targetJoinKeys"):
                        value = edge["properties"].get(side, {})
                        names = value.get("stringListValue") or json.loads(value.get("stringValue", "[]"))
                        sides.append(tuple(str(name).lower() for name in names))
                    found[(table, sides[0], target, sides[1])] = kind
        return found

    def change(self, operations: list[Json]) -> None:
        """Publish changes. AWS accepts changes to only one table at a time."""
        change_set = self.call("create-change-set", operations=operations)["id"]

        def finished() -> str | None:
            status = self.call("get-change-set", changeSetId=change_set)["status"]
            return None if status in ("DRAFT", "AUTHORIZED") else status

        status = wait_for(f"change set {change_set}", finished, minutes=10, every=3)
        if status != "PUBLISHED":
            raise AwsError(f"Change set {change_set} is {status}")


# --- dictionary --------------------------------------------------------------


def step_dictionary(db: str) -> None:
    graph = Graph(db)
    tasks = [
        task
        for task in graph.call("list-tasks")["items"]
        if task["type"] == "IMPORT_DATA_DICTIONARY" and task["status"] not in ("FAILED", "CANCELLED")
    ]
    if tasks:
        task_id = tasks[0]["id"]
    else:
        path = write_dictionary(db)
        document = {"name": path.name, "contentType": "CSV", "content": path.read_text()}
        task_id = graph.call(
            "start-task",
            "--cli-binary-format",
            "raw-in-base64-out",
            inputConfiguration={"importDataDictionary": {"documents": [document]}},
        )["id"]
        log(db, f"uploaded {path.name}")

    def finished() -> Json | None:
        task = graph.call("get-task", taskId=task_id)
        return task if task["status"] not in ("PENDING", "RUNNING", "IN_PROGRESS") else None

    task = wait_for("the dictionary import", finished, minutes=60)
    if task["status"] != "COMPLETED":
        raise AwsError(f"Dictionary import {task['status']}: {task}")
    created = task.get("statistics", {}).get("numberOfChangeSetsCreated", 0)
    log(db, f"dictionary imported, {created} change sets")


def write_dictionary(db: str) -> Path:
    """Every column meaning in full, with table and column names as in Glue."""
    path = OUT / db / "dictionary.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["table_name", "column_name", "description"])
        for (table, column), text in meanings(db).items():
            writer.writerow([table_prefix(db) + table, column, text])
    return path


# --- enrich ------------------------------------------------------------------


def text(value: str) -> Json:
    return {"stringValue": value}


def texts(values: tuple[str, ...]) -> Json:
    return {"stringListValue": list(values)}


def split_description(table: str, column: str, full: str) -> list[str]:
    """Split at line ends into parts that fit. Part 1 points to the others."""
    parts = [""]
    for line in full.split("\n"):
        while len(line) > DESCRIPTION_LIMIT:
            parts.append(line[:DESCRIPTION_LIMIT])
            line = line[DESCRIPTION_LIMIT:]
        if parts[-1] and len(parts[-1]) + len(line) + 1 > DESCRIPTION_LIMIT:
            parts.append("")
        parts[-1] += ("\n" if parts[-1] else "") + line
    parts = [part for part in parts if part]
    if len(parts) > 1:
        parts[0] += f"\n(More JSON fields are in the linked concept '{concept_name(table, column, 2)}'.)"
    return parts


def concept_name(table: str, column: str, part: int) -> str:
    return f"{table}.{column} JSON fields, part {part}"


def step_enrich(db: str) -> None:
    graph = Graph(db)
    described, keys = meanings(db), foreign_keys(db)
    fixed = added = 0
    for table in sorted({table for table, _ in described}):
        fixed += add_descriptions(graph, table, described)
        added += add_joins(graph, table, {key for key in keys if key[0] == table})
    log(db, f"added {fixed} full descriptions and {added} foreign keys")


def add_descriptions(graph: Graph, table: str, described: dict[Column, str]) -> int:
    changes: list[Json] = []
    overflow: list[tuple[str, str, list[str]]] = []
    for name, node in graph.columns(table).items():
        full = described.get((table, name.lower()))
        if full is None:
            continue
        parts = split_description(table, name, full)
        if same_text(parts[0], node["description"]):
            continue
        properties = {
            "nodeType": text("AWS::CONTEXT::COLUMN"),
            "name": text(name),
            "vendor": text("GLUE"),
            "tableNodeId": text(graph.table_id(table)),
            "description": text(parts[0]),
        }
        changes.append({"update": {"entity": {"nodeId": node["id"]}, "properties": properties}})
        if len(parts) > 1:
            overflow.append((name, node["id"], parts[1:]))
    # Concepts first: a column is only marked done once its other parts exist.
    for name, node_id, rest in overflow:
        for number, part in enumerate(rest, start=2):
            add_concept(graph, table, name, node_id, number, part)
    if changes:
        graph.change(changes)
    return len(changes)


def add_concept(graph: Graph, table: str, column: str, node_id: str, number: int, part: str) -> None:
    concept = re.sub(r"[^\w.\-]", "-", f"{table}.{column}.json-fields-part-{number}")
    properties = {
        "nodeType": text("AWS::CONTEXT::CONCEPT"),
        "conceptId": text(concept),
        "canonicalName": text(concept_name(table, column, number)),
        "definition": text(f"More fields inside the JSONB column {table}.{column}:\n{part}"),
    }
    graph.change([{"put": {"properties": properties}}])
    edge = {"from": f"concept:{concept}", "to": node_id}
    link = {"put": {"entity": {"edgeId": edge}, "properties": {"edgeType": text("AWS::CONTEXT::MAPS_TO")}}}
    for attempt in range(12):  # the new concept takes a moment to be usable
        try:
            return graph.change([link])
        except AwsError:
            if attempt == 11:
                raise
            time.sleep(10)


def add_joins(graph: Graph, table: str, keys: set[ForeignKey]) -> int:
    live = graph.joins(table, depth=2 if any(key[2] == table for key in keys) else 1)
    missing = keys - set(live)
    changes = []
    for target in sorted({key[2] for key in missing}):
        # One edge holds every declared key between two tables, so write them all.
        pair = sorted(key for key in keys if key[2] == target and live.get(key) != "JOINS_TO")
        declared = [{"columns": list(key[1]), "referencedColumns": list(key[3])} for key in pair]
        properties = {
            "edgeType": text("AWS::CONTEXT::DECLARED_JOINS_TO"),
            "vendor": text("RDS"),
            "foreignKeysJson": text(json.dumps(declared)),
        }
        if len(pair) == 1:
            properties["sourceJoinKeys"] = texts(pair[0][1])
            properties["targetJoinKeys"] = texts(pair[0][3])
        edge = {"from": graph.table_id(table), "to": graph.table_id(target)}
        changes.append({"put": {"entity": {"edgeId": edge}, "properties": properties}})
    if changes:
        graph.change(changes)
    return len(missing)


# --- verify ------------------------------------------------------------------


def step_verify(db: str) -> None:
    graph = Graph(db)
    described, keys = meanings(db), foreign_keys(db)
    tables = sorted({table for table, _ in described})
    live: dict[Column, str] = {}
    joins: set[ForeignKey] = set()
    for table in tables:
        for name, node in graph.columns(table).items():
            live[(table, name.lower())] = node["description"]
        loops = any(key[0] == key[2] == table for key in keys)
        joins |= set(graph.joins(table, depth=2 if loops else 1))
    wrong = [
        key for key, full in described.items()
        if key in live and not same_text(split_description(*key, full)[0], live[key])
    ]
    report = {
        "database": db,
        "agentContextId": graph.id,
        "tables": len(tables),
        "columns": len(described),
        "columnsMissing": [".".join(key) for key in sorted(set(described) - set(live))],
        "descriptionsWrong": [".".join(key) for key in sorted(wrong)],
        "descriptionsSplit": sum(len(split_description(*key, full)) > 1 for key, full in described.items()),
        "foreignKeys": len(keys),
        "foreignKeysMissing": sorted(map(str, keys - joins)),
        "joinsNotInSchema": sorted(map(str, joins - keys)),
    }
    ok = not (report["columnsMissing"] or wrong or report["foreignKeysMissing"])
    report["ok"] = ok
    path = OUT / db / "graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")
    log(
        db,
        f"{'OK' if ok else 'PROBLEMS'}: {len(tables)} tables, "
        f"{len(described) - len(report['columnsMissing'])}/{len(described)} columns, "
        f"{len(wrong)} wrong descriptions, {len(keys & joins)}/{len(keys)} foreign keys, "
        f"{len(joins - keys)} other joins ({path.relative_to(ROOT)})",
    )
    if not ok:
        raise AwsError(f"the graph is incomplete, see {path}")


# --- main --------------------------------------------------------------------


def run_database(db: str, steps: list[str]) -> bool:
    actions = {
        "load": step_load,
        "catalog": step_catalog,
        "context": step_context,
        "dictionary": step_dictionary,
        "enrich": step_enrich,
        "verify": step_verify,
    }
    for step in steps:
        try:
            actions[step](db)
        except Exception as exc:  # one database must not stop the others
            log(db, f"FAILED at {step}: {type(exc).__name__}: {exc}")
            return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("databases", nargs="*", metavar="database", help="default: all 18")
    parser.add_argument("--steps", nargs="+", choices=STEPS, default=STEPS, metavar="step")
    parser.add_argument("--parallel", type=int, default=6, help="databases at a time (default: 6)")
    args = parser.parse_args()
    databases = args.databases or DATABASES
    if unknown := set(databases) - set(DATABASES):
        parser.error(f"unknown databases: {', '.join(sorted(unknown))}")

    account()  # fail early when not logged in
    if "cluster" in args.steps:
        setup_cluster()
    steps = [step for step in STEPS if step in args.steps and step != "cluster"]
    if not steps:
        return
    with ThreadPoolExecutor(args.parallel) as pool:
        results = list(pool.map(lambda db: run_database(db, steps), databases))
    failed = [db for db, ok in zip(databases, results) if not ok]
    print(f"\n{len(databases) - len(failed)} of {len(databases)} databases done.")
    if failed:
        sys.exit(f"Failed, rerun to continue: {' '.join(failed)}")


if __name__ == "__main__":
    try:
        main()
    except AwsError as exc:
        sys.exit(str(exc))
