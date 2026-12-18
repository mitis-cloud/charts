import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError(f"duplicate YAML key: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping
)


def documents(text):
    return [doc for doc in yaml.load_all(text, Loader=UniqueLoader) if doc]


def render(chart, *values, success=True):
    with tempfile.TemporaryDirectory() as directory:
        command = ["helm", "template", "sample", str(chart), "--namespace", "example"]
        for i, value in enumerate(values):
            if isinstance(value, (Path, str)):
                path = value
            else:
                path = Path(directory) / f"values-{i}.json"
                path.write_text(json.dumps(value))
            command += ["-f", str(path)]
        result = subprocess.run(command, text=True, capture_output=True)
        if success:
            if result.returncode:
                raise AssertionError(result.stderr)
            docs = documents(result.stdout)
            identities = [
                (d["apiVersion"], d["kind"], d["metadata"]["name"]) for d in docs
            ]
            if len(identities) != len(set(identities)):
                raise AssertionError(f"duplicate resource identities: {identities}")
            return docs
        if not result.returncode:
            raise AssertionError("invalid values were accepted")
        if (
            "values don't meet" not in result.stderr
            and "execution error at" not in result.stderr
        ):
            raise AssertionError(
                f"failure was not contract validation: {result.stderr}"
            )
        return result.stderr


def resource(docs, kind, name=None):
    return next(
        d
        for d in docs
        if d["kind"] == kind and (not name or d["metadata"]["name"] == name)
    )


def expand_inputs(data, parameters):
    result = subprocess.run(
        ["go", "run", "."],
        cwd=ROOT / "tests/eso",
        input=json.dumps({"data": data, "parameters": parameters}),
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def expand_secret(secret, remote):
    parameters = {
        item["secretKey"]: remote[item["remoteRef"]["key"]]
        for item in secret["spec"]["data"]
    }
    return expand_inputs(secret["spec"]["target"]["template"]["data"], parameters)


class ServiceContract(unittest.TestCase):
    chart = ROOT / "charts/service"
    base = {"image": {"repository": "example.invalid/service", "tag": "fixture"}}

    def test_published_package_shape_and_examples(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(
                ["helm", "package", str(self.chart), "-d", directory],
                check=True,
                capture_output=True,
            )
            package = next(Path(directory).glob("*.tgz"))
            for path in sorted((ROOT / "examples/service").glob("*.yaml")):
                with self.subTest(example=path.name):
                    source = render(self.chart, path)
                    packaged = render(package, path)
                    self.assertEqual(source, packaged)
                    subprocess.run(
                        ["helm", "lint", "--strict", str(package), "-f", str(path)],
                        check=True,
                        capture_output=True,
                    )

    def test_success_cleanup_and_failed_result_ttl_are_independent(self):
        values = {
            "workload": "resources",
            "jobs": {
                "setup": {
                    "run": "after-ready",
                    "command": ["setup"],
                    "cleanup": "on-success",
                    "resultLifetime": "5m",
                }
            },
        }
        job = resource(render(self.chart, self.base, values), "Job")
        self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 300)
        self.assertEqual(
            job["metadata"]["annotations"]["helm.sh/hook-delete-policy"],
            "before-hook-creation,hook-succeeded",
        )
        render(
            self.chart,
            self.base,
            values,
            {"jobs": {"setup": {"cleanup": "10m"}}},
            success=False,
        )

    def test_private_ingress_uses_private_dns_zone(self):
        base = {
            "ports": {"http": 8080},
            "http": {"hostname": "internal.example.org", "exposure": "private"},
        }
        ingress = resource(render(self.chart, self.base, base), "Ingress")
        self.assertEqual(
            ingress["metadata"]["annotations"][
                "external-dns.alpha.kubernetes.io/route53-private-zone"
            ],
            "true",
        )

    def test_unknown_and_future_fields_fail(self):
        for invalid in [
            {"mitis": {}},
            {"rawResources": {}},
            {"workload": "daemon"},
            {"capacity": {"instnaces": 2}},
            {"storage": {"disk": {"access": "exclusive", "size": "20Gi"}}},
            {"storage": {"disk": {"existing": "other", "size": "20Gi"}}},
            {"storage": {"disk": {"access": "shared", "perInstance": True}}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_environment_layers_can_remove_optional_storage_and_secret_keys(self):
        service = {
            "storage": {"assets": {"existing": "shared-assets"}},
            "mounts": {"assets": "/srv"},
            "environment": {
                "REQUIRED": {"ssm": "required"},
                "OPTIONAL": {"ssm": "optional"},
            },
        }
        override = {
            "storage": {"assets": None},
            "mounts": {"assets": None},
            "environment": {"OPTIONAL": None},
        }
        docs = render(self.chart, self.base, service, override)
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertNotIn("volumes", pod)
        self.assertNotIn("volumeMounts", pod["containers"][0])
        self.assertEqual([e["name"] for e in pod["containers"][0]["env"]], ["REQUIRED"])
        self.assertEqual(
            [
                d["remoteRef"]["key"]
                for d in resource(docs, "ExternalSecret")["spec"]["data"]
            ],
            ["required"],
        )
        render(
            self.chart, self.base, service, {"storage": {"assets": None}}, success=False
        )
        empty = render(
            self.chart,
            self.base,
            service,
            override,
            {"environment": {"REQUIRED": None}},
        )
        self.assertFalse(any(d["kind"] == "ExternalSecret" for d in empty))
        self.assertNotIn(
            "env",
            resource(empty, "Deployment")["spec"]["template"]["spec"]["containers"][0],
        )

    def test_explicit_manual_task_can_share_its_resource_only_release(self):
        service = {
            "workload": "resources",
            "jobs": {
                "reset": {
                    "run": "manual",
                    "command": ["reset"],
                    "environment": {"TOKEN": {"ssm": "token"}},
                },
                "other": {"run": "manual", "command": ["other"]},
            },
        }
        ordinary = render(self.chart, self.base, service)
        self.assertEqual([d["kind"] for d in ordinary], ["ExternalSecret"])
        selected = render(self.chart, self.base, service, {"render": {"task": "reset"}})
        self.assertEqual([d["kind"] for d in selected], ["ExternalSecret", "Job"])
        self.assertEqual(resource(selected, "Job")["metadata"]["name"], "sample-reset")
        self.assertEqual(
            resource(selected, "Job")["metadata"]["annotations"]["helm.sh/hook"],
            "post-install,post-upgrade",
        )
        render(
            self.chart,
            self.base,
            service,
            {"render": {"task": "missing"}},
            success=False,
        )

    def test_projected_identity_tokens_rotate_and_are_explicit(self):
        values = {
            "account": "identity-client",
            "tokens": {
                "federation": {
                    "audience": "sts.amazonaws.com",
                    "path": "/var/run/identity",
                    "lifetime": 86400,
                }
            },
            "sidecars": {"observer": {"command": ["observe"]}},
            "jobs": {
                "verify": {
                    "run": "after-ready",
                    "account": "verifier",
                    "tokens": {
                        "check": {"audience": "verification", "path": "/var/run/check"}
                    },
                }
            },
        }
        docs = render(self.chart, self.base, values)
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "identity-client")
        self.assertFalse(pod["automountServiceAccountToken"])
        projection = pod["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertEqual(
            projection,
            {
                "audience": "sts.amazonaws.com",
                "expirationSeconds": 86400,
                "path": "token",
            },
        )
        mount = pod["containers"][0]["volumeMounts"][0]
        self.assertTrue(mount["readOnly"])
        self.assertNotIn("subPath", mount)
        self.assertNotIn("volumeMounts", pod["containers"][1])
        job = resource(docs, "Job")["spec"]["template"]["spec"]
        self.assertEqual(job["serviceAccountName"], "verifier")
        self.assertEqual(
            job["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"][
                "expirationSeconds"
            ],
            3600,
        )
        for override in [
            {"tokens": {"federation": {"path": "/"}}},
            {"tokens": {"federation": {"path": "/var/../identity"}}},
            {"tokens": {"federation": {"lifetime": 599}}},
            {"tokens": {"federation": {"audience": ""}}},
            {
                "files": {
                    "overlap": {
                        "path": "/var/run/identity/config",
                        "content": "literal",
                    }
                }
            },
            {"workload": "resources"},
        ]:
            with self.subTest(override=override):
                render(self.chart, self.base, values, override, success=False)

    def test_fixed_response_is_bounded_and_ingress_only(self):
        values = ROOT / "examples/service/response.yaml"
        docs = render(self.chart, values)
        self.assertEqual([d["kind"] for d in docs], ["Ingress"])
        ingress = docs[0]
        action = json.loads(
            ingress["metadata"]["annotations"][
                "alb.ingress.kubernetes.io/actions.maintenance"
            ]
        )
        self.assertEqual(action["FixedResponseConfig"]["StatusCode"], "503")
        self.assertEqual(
            ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"],
            {"name": "maintenance", "port": {"name": "use-annotation"}},
        )
        for invalid in [
            {"response": {"status": 302}},
            {"response": {"body": "é" * 600}},
            {"render": {"routing": "gateway"}},
            {"http": {"port": "http"}},
            {"workload": "deployment", **self.base},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, values, invalid, success=False)

    def test_structured_inputs_preserve_types_and_treat_strings_as_data(self):
        literal = '"{{ fail "not code" }}"\n\\'
        values = {
            "workload": "resources",
            "facts": {"enabled": False, "count": 0},
            "files": {
                "config": {
                    "path": "/config.json",
                    "json": {
                        "enabled": {"fact": "enabled"},
                        "count": {"fact": "count"},
                        "literal": literal,
                        "password": {"ssm": "password"},
                        "items": [None, True, 7, "7"],
                    },
                }
            },
        }
        secret = resource(render(self.chart, values), "ExternalSecret")
        password = '"newline\n{{ .unsafe }}\\'
        output = expand_secret(secret, {"password": password})
        self.assertEqual(
            json.loads(output["config"]),
            {
                "enabled": False,
                "count": 0,
                "literal": literal,
                "password": password,
                "items": [None, True, 7, "7"],
            },
        )
        render(self.chart, values, {"facts": {"enabled": None}}, success=False)
        render(
            self.chart,
            values,
            {
                "files": {
                    "config": {"json": {"password": {"ssm": "password", "extra": True}}}
                }
            },
            success=False,
        )

    def test_explicit_job_security_and_retention(self):
        docs = render(self.chart, ROOT / "examples/service/scheduled-connector.yaml")
        cron = resource(docs, "CronJob")
        self.assertEqual(cron["spec"]["timeZone"], "Etc/UTC")
        job = cron["spec"]["jobTemplate"]["spec"]
        self.assertEqual(job["activeDeadlineSeconds"], 240)
        pod = job["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/arch": "amd64"})
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(
            pod["securityContext"],
            {"fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
        )
        self.assertEqual(
            pod["containers"][0]["securityContext"],
            {
                "runAsUser": 65532,
                "runAsGroup": 65532,
                "runAsNonRoot": True,
                "readOnlyRootFilesystem": True,
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        )
        values = {
            "workload": "resources",
            "jobs": {
                "configure": {
                    "image": self.base["image"],
                    "run": "after-ready",
                    "timeout": "none",
                    "cleanup": "5m",
                    "account": "cloud-worker",
                }
            },
        }
        job = resource(render(self.chart, values), "Job")
        self.assertNotIn("activeDeadlineSeconds", job["spec"])
        self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 300)
        self.assertEqual(
            job["metadata"]["annotations"]["helm.sh/hook-delete-policy"],
            "before-hook-creation",
        )
        self.assertFalse(job["spec"]["template"]["spec"]["enableServiceLinks"])
        self.assertEqual(
            job["spec"]["template"]["spec"]["serviceAccountName"], "cloud-worker"
        )
        render(
            self.chart,
            self.base,
            {"security": "restricted", "identity": {"user": 0}},
            success=False,
        )
        render(
            self.chart,
            self.base,
            {
                "jobs": {"task": {"run": "before", "account": "existing"}},
                "permissions": [
                    {"group": "", "resources": ["pods"], "actions": ["get"]}
                ],
            },
            success=False,
        )

    def test_zero_and_optional_availability(self):
        for replicas in [0, 1, 3]:
            deployment = resource(
                render(self.chart, self.base, {"capacity": {"instances": replicas}}),
                "Deployment",
            )
            self.assertEqual(replicas, deployment["spec"]["replicas"])
            pod = deployment["spec"]["template"]["spec"]
            self.assertNotIn("topologySpreadConstraints", pod)
            self.assertNotIn("cpu", pod["containers"][0]["resources"]["limits"])
        render(self.chart, self.base, {"availability": {"zones": 2}}, success=False)

    def test_api_token_follows_chart_owned_access(self):
        def mounted(values):
            deployment = resource(render(self.chart, self.base, values), "Deployment")
            return deployment["spec"]["template"]["spec"]["automountServiceAccountToken"]

        self.assertFalse(mounted({}))
        self.assertFalse(mounted({"account": "existing"}))
        self.assertTrue(mounted({"permissions": [{"group": "", "resources": ["pods"], "actions": ["get"]}]}))
        self.assertTrue(mounted({"outputs": {"token": {"ssm": "token"}}}))
        render(self.chart, self.base, {"apiToken": True}, success=False)

    def test_inputs_helpers_and_whole_image_inheritance(self):
        values = copy.deepcopy(self.base)
        values.update(
            {
                "environment": {"PRIVATE": {"ssm": "private"}},
                "secretPrefix": "test-",
                "storage": {"work": {"temporary": True}},
                "mounts": {"work": "/work"},
                "init": {"prepare": {"command": ["prepare"]}},
                "sidecars": {
                    "read": {
                        "image": {
                            "repository": "example.invalid/reader",
                            "tag": "independent",
                        }
                    }
                },
            }
        )
        values["image"]["digest"] = "sha256:" + "a" * 64
        docs = render(self.chart, values)
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(
            pod["containers"][0]["image"], pod["initContainers"][0]["image"]
        )
        self.assertEqual(
            "example.invalid/reader:independent", pod["containers"][1]["image"]
        )
        self.assertNotIn("env", pod["initContainers"][0])
        self.assertNotIn("volumeMounts", pod["initContainers"][0])
        self.assertEqual(
            "test-private",
            resource(docs, "ExternalSecret")["spec"]["data"][0]["remoteRef"]["key"],
        )
        values["init"]["prepare"]["image"] = {"tag": "not-a-partial-override"}
        render(self.chart, values, success=False)

    def test_storage_identity_and_literal_files(self):
        docs = render(self.chart, ROOT / "examples/service/storage.yaml")
        claim = resource(docs, "PersistentVolumeClaim")
        self.assertEqual("efs-sc", claim["spec"]["storageClassName"])
        self.assertEqual(["ReadWriteMany"], claim["spec"]["accessModes"])
        self.assertEqual(
            "keep", claim["metadata"]["annotations"]["helm.sh/resource-policy"]
        )
        self.assertIn(
            "{{ do_not_evaluate_this }}",
            next(iter(resource(docs, "ConfigMap")["data"].values())),
        )
        self.assertEqual(1, sum(d["kind"] == "PersistentVolumeClaim" for d in docs))
        argo_docs = render(
            self.chart,
            ROOT / "examples/service/storage.yaml",
            {"render": {"engine": "argo", "order": 1}},
        )
        self.assertEqual(
            resource(argo_docs, "Deployment")["metadata"]["annotations"][
                "argocd.argoproj.io/sync-wave"
            ],
            resource(argo_docs, "PersistentVolumeClaim")["metadata"]["annotations"][
                "argocd.argoproj.io/sync-wave"
            ],
        )

    def test_false_facts_and_apex_routes(self):
        docs = render(
            self.chart,
            self.base,
            {
                "facts": {"flag": False, "zero": 0},
                "environment": {"FLAG": {"fact": "flag"}, "ZERO": {"fact": "zero"}},
                "domain": "example.com",
                "ports": {"http": 80},
                "http": {
                    "exposure": "public",
                    "subdomain": "",
                    "priority": 200,
                    "redirectFromHttp": True,
                },
            },
        )
        env = resource(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0][
            "env"
        ]
        self.assertEqual(
            {"FLAG": "false", "ZERO": "0"}, {e["name"]: e["value"] for e in env}
        )
        ingress = resource(docs, "Ingress")
        self.assertEqual("example.com", ingress["spec"]["rules"][0]["host"])
        self.assertEqual(
            "200",
            ingress["metadata"]["annotations"]["alb.ingress.kubernetes.io/group.order"],
        )
        self.assertEqual(
            [{"HTTP": 80}, {"HTTPS": 443}],
            json.loads(
                ingress["metadata"]["annotations"][
                    "alb.ingress.kubernetes.io/listen-ports"
                ]
            ),
        )

    def test_coordinated_jobs_run_after_prior_services(self):
        docs = render(
            self.chart,
            ROOT / "examples/service/jobs.yaml",
            {"render": {"engine": "argo", "order": 1}},
        )
        for doc in docs:
            wave = int(doc["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"])
            self.assertGreater(wave, 19)
            if doc["kind"] == "CronJob":
                self.assertEqual(110, wave)

    def test_invalid_references_and_overlap(self):
        for invalid in [
            {"mounts": {"missing": "/data"}},
            {
                "storage": {"work": {"temporary": True}},
                "mounts": {"work": {"path": "/data", "subdirectory": "a/../b"}},
            },
            {"updates": {"strategy": "replace"}, "disruption": {"surgeBeforeEviction": True}},
            {"updates": {"strategy": "canary"}},
            {"health": {"readiness": {"tcp": "missing"}}},
            {"workload": "resources", "command": ["silently-ignored"]},
            {"capacity": {"cpu": "banana"}},
            {"capacity": {"cpu": -1}},
            {"jobs": {"cron": {"schedule": "* * * * *", "cleanup": "next-run"}}},
            {"jobs": {"once": {"run": "before", "history": {"failed": 1}}}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_gpus_reserve_whole_devices(self):
        docs = render(self.chart, self.base, {"capacity": {"gpus": 1}})
        resources = resource(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]["resources"]
        self.assertEqual("1", resources["requests"]["nvidia.com/gpu"])
        self.assertEqual("1", resources["limits"]["nvidia.com/gpu"])
        for invalid in [{"capacity": {"gpus": 0}}, {"capacity": {"gpus": "1"}}]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_native_layering_replaces_lists_and_removes_nulls(self):
        docs = render(
            self.chart,
            self.base,
            {"args": ["one", "two"], "environment": {"KEEP": "a", "DROP": "b"}},
            {"args": ["three"], "environment": {"DROP": None}},
        )
        container = resource(docs, "Deployment")["spec"]["template"]["spec"][
            "containers"
        ][0]
        self.assertEqual(["three"], container["args"])
        self.assertEqual([{"name": "KEEP", "value": "a"}], container["env"])

    def test_stable_split_has_no_duplicate_owners(self):
        path = ROOT / "examples/service/storage.yaml"
        all_docs = render(self.chart, path)
        inputs = render(self.chart, path, {"render": {"part": "inputs"}})
        runtime = render(self.chart, path, {"render": {"part": "runtime"}})
        identity = lambda d: (d["kind"], d["metadata"]["name"])
        self.assertFalse(set(map(identity, inputs)) & set(map(identity, runtime)))
        self.assertEqual(
            set(map(identity, all_docs)), set(map(identity, inputs + runtime))
        )

    def test_scheduled_helpers_keep_a_separate_release_owner(self):
        path = ROOT / "examples/service/jobs.yaml"
        application = render(self.chart, path, {"render": {"part": "application"}})
        scheduled = render(self.chart, path, {"render": {"part": "scheduled"}})
        self.assertEqual(["CronJob"], [doc["kind"] for doc in scheduled])
        combined = application + scheduled
        identity = lambda doc: (doc["kind"], doc["metadata"]["name"])
        self.assertEqual(
            sorted(map(identity, render(self.chart, path))),
            sorted(map(identity, combined)),
        )

    def test_job_gates_and_manual_exclusion(self):
        path = ROOT / "examples/service/jobs.yaml"
        helm = render(self.chart, path)
        self.assertFalse(any(d["metadata"]["name"] == "migrations-reset" for d in helm))
        job = resource(helm, "Job")
        self.assertEqual(
            "post-install,post-upgrade", job["metadata"]["annotations"]["helm.sh/hook"]
        )
        argo = render(self.chart, path, {"render": {"engine": "argo"}})
        self.assertEqual(
            "Sync",
            resource(argo, "Job")["metadata"]["annotations"]["argocd.argoproj.io/hook"],
        )
        task = render(self.chart, path, {"render": {"part": "task", "task": "reset"}})
        self.assertEqual(["migrations-reset"], [d["metadata"]["name"] for d in task])
        before = {"jobs": {"migrate": {"run": "before"}}}
        render(self.chart, path, before, success=False)
        render(self.chart, path, before, {"render": {"part": "runtime"}})

    def test_external_capacity_leaves_the_understudy_baseline_to_the_scaler(self):
        canary = ROOT / "examples/service/canary.yaml"
        pinned = render(self.chart, canary, {"render": {"engine": "argo"}})
        self.assertIn("baselineReplicas", resource(pinned, "Understudy")["spec"])
        external = render(self.chart, canary, {"render": {"engine": "argo", "capacity": "external"}})
        self.assertNotIn("baselineReplicas", resource(external, "Understudy")["spec"])

    def test_canary_has_initial_smoke_and_scoped_capacity(self):
        docs = render(self.chart, ROOT / "examples/service/canary.yaml")
        rollout = resource(docs, "Rollout")
        steps = rollout["spec"]["strategy"]["canary"]["steps"]
        self.assertEqual(
            [0, 10, 50, 100], [s["setWeight"] for s in steps if "setWeight" in s]
        )
        self.assertEqual(3, sum("analysis" in s for s in steps))
        self.assertEqual(
            0, resource(docs, "AnalysisTemplate")["spec"]["metrics"][0]["failureLimit"]
        )
        self.assertEqual(
            rollout["spec"]["replicas"],
            resource(docs, "Understudy")["spec"]["baselineReplicas"],
        )
        self.assertEqual(
            "10",
            resource(docs, "Job")["metadata"]["annotations"][
                "argocd.argoproj.io/sync-wave"
            ],
        )


    def test_mesh_canary_keeps_rollouts_for_simpler_services(self):
        docs = render(self.chart, ROOT / "examples/service/mesh-canary.yaml")
        kinds = {d["kind"] for d in docs}
        self.assertLessEqual({"Deployment", "Canary", "HorizontalPodAutoscaler"}, kinds)
        self.assertFalse(kinds & {"Rollout", "AnalysisTemplate", "HTTPRoute"})
        deployment = resource(docs, "Deployment")
        self.assertEqual({"app": "gateway"}, deployment["spec"]["selector"]["matchLabels"])
        self.assertNotIn("replicas", deployment["spec"])
        self.assertFalse([d for d in docs if d["kind"] == "Service"])
        template = deployment["spec"]["template"]
        self.assertEqual("gateway", template["metadata"]["labels"]["app.kubernetes.io/name"])
        self.assertEqual("enabled", template["metadata"]["annotations"]["linkerd.io/inject"])
        self.assertEqual(
            "5432,6379,9092",
            template["metadata"]["annotations"]["config.linkerd.io/skip-outbound-ports"],
        )
        spread = template["spec"]["topologySpreadConstraints"][0]
        self.assertEqual({"app": "gateway"}, spread["labelSelector"]["matchLabels"])
        self.assertEqual(["pod-template-hash"], spread["matchLabelKeys"])
        self.assertEqual(
            {"app": "gateway-primary"},
            resource(docs, "PodDisruptionBudget")["spec"]["selector"]["matchLabels"],
        )
        hpa = resource(docs, "HorizontalPodAutoscaler")["spec"]
        self.assertEqual((3, 3), (hpa["minReplicas"], hpa["maxReplicas"]))
        self.assertEqual("main", hpa["metrics"][0]["containerResource"]["container"])
        canary = resource(docs, "Canary")["spec"]
        self.assertFalse(canary["skipAnalysis"])
        self.assertEqual(8000, canary["service"]["port"])
        self.assertEqual("http", canary["service"]["targetPort"])
        backend = resource(docs, "Ingress")["spec"]["rules"][0]["http"]["paths"][0]["backend"]
        self.assertEqual({"name": "http"}, backend["service"]["port"])
        self.assertEqual("5xx", canary["service"]["apex"]["annotations"]["retry.linkerd.io/http"])
        self.assertEqual(
            [("linkerd-http-success-rate", {"min": 99}), ("linkerd-http-request-duration", {"max": 500})],
            [(m["name"], m["thresholdRange"]) for m in canary["analysis"]["metrics"]],
        )
        self.assertIn(
            "http://gateway.example:8000/healthcheck",
            canary["analysis"]["webhooks"][0]["metadata"]["cmd"],
        )

    def test_grpc_canary_without_checks_skips_analysis_and_git_capacity(self):
        docs = render(self.chart, ROOT / "examples/service/grpc.yaml")
        canary = resource(docs, "Canary")["spec"]
        self.assertTrue(canary["skipAnalysis"])
        self.assertNotIn("metrics", canary["analysis"])
        self.assertNotIn("autoscalerRef", canary)
        self.assertEqual("kubernetes.io/h2c", canary["service"]["appProtocol"])
        self.assertEqual(50051, canary["service"]["targetPort"])
        self.assertEqual(
            "internal,unavailable",
            canary["service"]["apex"]["annotations"]["retry.linkerd.io/grpc"],
        )
        plain = render(self.chart, self.base, {"ports": {"grpc": 50051}})
        self.assertEqual(
            "kubernetes.io/h2c", resource(plain, "Service")["spec"]["ports"][0]["appProtocol"]
        )
        self.assertFalse([d for d in docs if d["kind"] == "HorizontalPodAutoscaler"])

    def test_mesh_without_canary_only_joins_the_mesh(self):
        docs = render(self.chart, self.base, {"mesh": True})
        self.assertFalse([d for d in docs if d["kind"] == "Canary"])
        deployment = resource(docs, "Deployment")
        self.assertIn("app.kubernetes.io/name", deployment["spec"]["selector"]["matchLabels"])
        self.assertEqual("enabled", deployment["spec"]["template"]["metadata"]["annotations"]["linkerd.io/inject"])

    def test_mesh_canary_rejects_what_it_cannot_honour(self):
        mesh = {
            "mesh": True,
            "ports": {"http": 8080},
            "updates": {"strategy": "canary"},
            "render": {"engine": "argo"},
        }
        render(self.chart, self.base, mesh)
        http = {"exposure": "public", "hostname": "api.test.example.com"}
        job = {"command": ["/smoke"], "timeout": "1m", "capacity": {"cpu": "100m"}}
        for invalid in [
            {"render": {"engine": "helm"}},
            {"capacity": {"instances": 0}},
            {"updates": {"smoke": job}},
            {"disruption": {"surgeBeforeEviction": True}},
            {"http": http, "render": {"routing": "gateway"}},
            {"ports": {"metrics": 9090}},
            {"ports": {"grpc": 50051, "http": None}, "updates": {"canary": {"testPath": "/"}}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, mesh, invalid, success=False)
        render(self.chart, self.base, {"updates": {"canary": {"testPath": "/"}}}, success=False)
        render(self.chart, self.base, {"workload": "resources", "mesh": True}, success=False)

    def test_availability_tolerates_node_loss_and_bounds_disruption(self):
        docs = render(
            self.chart,
            self.base,
            {"capacity": {"instances": 2}, "availability": {"zones": 2}, "placement": "stable"},
        )
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertEqual("Honor", pod["topologySpreadConstraints"][0]["nodeTaintsPolicy"])
        self.assertEqual(
            ["env", "node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"],
            [t["key"] for t in pod["tolerations"]],
        )
        budget = resource(docs, "PodDisruptionBudget")["spec"]
        self.assertEqual(1, budget["maxUnavailable"])
        self.assertEqual("sample", budget["selector"]["matchLabels"]["app.kubernetes.io/name"])
        self.assertFalse(
            [d for d in render(self.chart, self.base) if d["kind"] == "PodDisruptionBudget"]
        )

    def test_command_health_checks_run_inside_the_container(self):
        docs = render(
            self.chart,
            self.base,
            {
                "health": {
                    "readiness": {"command": ["/bin/check", "--ready"], "interval": 5, "failures": 4},
                    "liveness": {"command": ["/bin/check"]},
                }
            },
        )
        container = resource(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(
            container["readinessProbe"],
            {
                "exec": {"command": ["/bin/check", "--ready"]},
                "initialDelaySeconds": 0,
                "periodSeconds": 5,
                "timeoutSeconds": 2,
                "failureThreshold": 4,
            },
        )
        self.assertEqual(container["livenessProbe"]["exec"], {"command": ["/bin/check"]})
        for invalid in [
            {"health": {"readiness": {"command": []}}},
            {"health": {"readiness": {"command": ["check"], "http": "/ready"}}},
            {"health": {"readiness": {"command": ["check"], "tcp": 8080}}},
            {"health": {"readiness": {"command": ["check"], "port": "http"}}},
            {"health": {"readiness": {"command": "check"}}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_shutdown_command_runs_before_the_stop_signal(self):
        docs = render(
            self.chart,
            self.base,
            {
                "shutdown": {"grace": 120, "command": ["/bin/server", "--drain"]},
                "sidecars": {"proxy": {}},
            },
        )
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(pod["terminationGracePeriodSeconds"], 120)
        main, proxy = pod["containers"]
        self.assertEqual(
            main["lifecycle"], {"preStop": {"exec": {"command": ["/bin/server", "--drain"]}}}
        )
        self.assertNotIn("lifecycle", proxy)
        pod = resource(render(self.chart, self.base, {"shutdown": {"command": ["drain"]}}), "Deployment")
        self.assertEqual(pod["spec"]["template"]["spec"]["terminationGracePeriodSeconds"], 30)
        pod = resource(render(self.chart, self.base, {"shutdown": 45}), "Deployment")
        self.assertEqual(pod["spec"]["template"]["spec"]["terminationGracePeriodSeconds"], 45)
        self.assertNotIn("lifecycle", pod["spec"]["template"]["spec"]["containers"][0])
        for invalid in [
            {"shutdown": {"grace": 60}},
            {"shutdown": {"command": []}},
            {"shutdown": {"command": ["drain"], "signal": "USR2"}},
            {"workload": "resources", "shutdown": {"command": ["drain"]}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_load_balancer_can_check_a_separate_port(self):
        values = {
            "domain": "example.com",
            "ports": {"http": 8080, "management": {"target": 9000, "listen": 9000}},
            "http": {
                "exposure": "public",
                "healthcheck": {"path": "/health/ready", "port": "management"},
            },
        }
        annotations = resource(render(self.chart, self.base, values), "Ingress")["metadata"]["annotations"]
        self.assertEqual(annotations["alb.ingress.kubernetes.io/healthcheck-port"], "9000")
        self.assertEqual(annotations["alb.ingress.kubernetes.io/healthcheck-path"], "/health/ready")
        values["http"]["healthcheck"] = {"path": "/health/ready"}
        annotations = resource(render(self.chart, self.base, values), "Ingress")["metadata"]["annotations"]
        self.assertNotIn("alb.ingress.kubernetes.io/healthcheck-port", annotations)
        values["http"]["healthcheck"] = {"port": "missing"}
        render(self.chart, self.base, values, success=False)
        values["http"]["healthcheck"] = {"port": "management"}
        render(self.chart, self.base, values, {"render": {"routing": "gateway"}}, success=False)

    def test_oidc_is_scoped_to_each_ingress(self):
        provider = {
            "issuer": "https://id.example.org/",
            "authorizationEndpoint": "https://id.example.org/authorize",
            "tokenEndpoint": "https://id.example.org/token",
            "userInfoEndpoint": "https://id.example.org/userinfo",
            "secretName": "reports-client",
        }
        route = {"exposure": "public", "subdomain": "reports", "oidc": provider}
        values = {
            "domain": "example.org",
            "ports": {"http": 8000},
            "http": {
                **route,
                "also": {
                    "admin": {**route, "subdomain": "admin", "oidc": {
                        **provider, "secretName": "admin-client", "scope": "openid email", "sessionTimeout": 300,
                    }},
                    "internal": {"exposure": "private", "subdomain": "internal"},
                },
            },
        }
        docs = render(self.chart, self.base, values)
        prefix = "alb.ingress.kubernetes.io/auth-"
        auth = {
            d["metadata"]["name"]: {k[len(prefix):]: v for k, v in d["metadata"]["annotations"].items() if k.startswith(prefix)}
            for d in docs if d["kind"] == "Ingress"
        }
        self.assertEqual(auth["sample-internal"], {})
        for name, secret, scope, timeout in [
            ("sample", "reports-client", "openid", "900"),
            ("sample-admin", "admin-client", "openid email", "300"),
        ]:
            self.assertEqual(auth[name]["type"], "oidc")
            self.assertEqual(auth[name]["on-unauthenticated-request"], "authenticate")
            self.assertEqual(auth[name]["scope"], scope)
            self.assertEqual(auth[name]["session-timeout"], timeout)
            self.assertEqual(auth[name]["session-cookie"], f"AuthSession-example-{name}")
            self.assertEqual(json.loads(auth[name]["idp-oidc"]), {**provider, "secretName": secret})
        for invalid in [{}, {**provider, "secretName": ""}, {**provider, "scope": "email"},
                        {**provider, "sessionTimeout": 0}, {**provider, "tokenEndpoint": "http://id.example.org"}]:
            with self.subTest(oidc=invalid):
                render(self.chart, self.base, {**values, "http": {**route, "oidc": invalid}}, success=False)
        for http in [route, {"exposure": "private", "also": {"reports": route}}]:
            render(self.chart, self.base, {**values, "http": http, "render": {"routing": "gateway"}}, success=False)
        render(self.chart, {"domain": "example.org", "http": route, "workload": "resources",
                            "response": {"status": 403, "body": "denied"}}, success=False)

    def test_additional_routes_share_the_port_and_health_check(self):
        values = {
            "domain": "example.com",
            "ports": {"http": 8080, "management": 9000},
            "http": {
                "exposure": "public",
                "subdomain": "api",
                "priority": 10,
                "healthcheck": {"path": "/ready", "port": "management"},
                "also": {
                    "console": {"exposure": "private", "subdomain": "console", "paths": ["/admin"]},
                    "legacy": {"exposure": "public", "hostname": "old.example.net", "redirectFromHttp": True},
                    "dropped": None,
                },
            },
        }
        docs = render(self.chart, self.base, values)
        ingresses = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Ingress"}
        self.assertEqual(set(ingresses), {"sample", "sample-console", "sample-legacy"})
        console = ingresses["sample-console"]
        self.assertEqual(console["spec"]["ingressClassName"], "example-private")
        self.assertEqual(console["spec"]["rules"][0]["host"], "console.example.com")
        path = console["spec"]["rules"][0]["http"]["paths"][0]
        self.assertEqual(path["path"], "/admin")
        self.assertEqual(path["backend"], {"service": {"name": "sample", "port": {"number": 80}}})
        annotations = console["metadata"]["annotations"]
        self.assertEqual(annotations["alb.ingress.kubernetes.io/healthcheck-port"], "9000")
        self.assertEqual(annotations["alb.ingress.kubernetes.io/healthcheck-path"], "/ready")
        self.assertEqual(annotations["external-dns.alpha.kubernetes.io/route53-private-zone"], "true")
        self.assertNotIn("alb.ingress.kubernetes.io/group.order", annotations)
        self.assertEqual(ingresses["sample"]["spec"]["ingressClassName"], "example-public")
        self.assertEqual(ingresses["sample-legacy"]["spec"]["rules"][0]["host"], "old.example.net")
        self.assertEqual(len([d for d in docs if d["kind"] == "Service"]), 1)

        gateway = {
            "domain": "example.com",
            "ports": {"http": 8080},
            "render": {"routing": "gateway"},
            "http": {
                "exposure": "public",
                "also": {"console": {"exposure": "private", "subdomain": "console", "redirectFromHttp": True}},
            },
        }
        routes = {d["metadata"]["name"]: d for d in render(self.chart, self.base, gateway) if d["kind"] == "HTTPRoute"}
        self.assertEqual(set(routes), {"sample", "sample-console", "sample-console-http"})
        self.assertEqual(routes["sample-console"]["spec"]["parentRefs"][0]["name"], "private")
        self.assertEqual(routes["sample-console"]["spec"]["hostnames"], ["console.example.com"])
        self.assertEqual(routes["sample-console"]["spec"]["rules"][0]["backendRefs"][0]["name"], "sample")

        also = lambda route, **http: {"domain": "example.com", "ports": {"http": 8080}, "http": {"exposure": "public", "also": {"console": route}, **http}}
        for invalid in [
            also({"exposure": "private"}),
            also({"subdomain": "console"}),
            also({"exposure": "private", "subdomain": "console", "port": "http"}),
            {**also({"exposure": "private", "subdomain": "console", "priority": 5}), "render": {"routing": "gateway"}},
            {"ports": {"http": 8080}, "http": {"exposure": "public", "hostname": "a.example.net", "also": {"console": {"exposure": "private", "subdomain": "console"}}}},
            {**also({"exposure": "private", "subdomain": "console"}, redirectFromHttp=True), "render": {"routing": "gateway"}, "http": {"exposure": "public", "redirectFromHttp": True, "also": {"http": {"exposure": "private", "subdomain": "console"}}}},
            {**also({"exposure": "private", "subdomain": "console"}), "mesh": True, "updates": {"strategy": "canary"}, "render": {"engine": "argo"}},
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_node_availability_spreads_without_a_zone_constraint(self):
        docs = render(self.chart, self.base, {"capacity": {"instances": 3}, "availability": {"nodes": True}})
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        (spread,) = pod["topologySpreadConstraints"]
        self.assertEqual(spread["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(spread["minDomains"], 3)
        self.assertEqual(spread["whenUnsatisfiable"], "DoNotSchedule")
        self.assertEqual(
            ["node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"],
            [t["key"] for t in pod["tolerations"]],
        )
        self.assertEqual(1, resource(docs, "PodDisruptionBudget")["spec"]["maxUnavailable"])
        both = render(self.chart, self.base, {"capacity": {"instances": 4}, "availability": {"zones": 2, "nodes": True}})
        spreads = resource(both, "Deployment")["spec"]["template"]["spec"]["topologySpreadConstraints"]
        self.assertEqual(
            [("topology.kubernetes.io/zone", 2), ("kubernetes.io/hostname", 4)],
            [(s["topologyKey"], s["minDomains"]) for s in spreads],
        )
        for invalid in [{"availability": {}}, {"availability": {"nodes": False}}, {"availability": {"nodes": 2}}]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_permissions_bind_an_existing_account(self):
        permissions = [
            {"group": "batch", "resources": ["jobs"], "actions": ["create", "deletecollection"]}
        ]
        docs = render(
            self.chart,
            self.base,
            {
                "account": "launcher",
                "permissions": permissions,
                "jobs": {
                    "same": {"run": "before", "account": "launcher"},
                    "other": {"run": "before", "account": "reporter"},
                    "plain": {"run": "before"},
                },
            },
        )
        self.assertFalse([d for d in docs if d["kind"] == "ServiceAccount"])
        self.assertEqual(
            resource(docs, "Role")["rules"],
            [{"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create", "deletecollection"]}],
        )
        self.assertEqual(
            resource(docs, "RoleBinding")["subjects"],
            [{"kind": "ServiceAccount", "name": "launcher", "namespace": "example"}],
        )
        pod = resource(docs, "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "launcher")
        self.assertTrue(pod["automountServiceAccountToken"])
        job = lambda name: resource(docs, "Job", f"sample-{name}")["spec"]["template"]["spec"]
        self.assertTrue(job("same")["automountServiceAccountToken"])
        self.assertFalse(job("other")["automountServiceAccountToken"])
        self.assertFalse(job("plain")["automountServiceAccountToken"])
        self.assertNotIn("serviceAccountName", job("plain"))

        owned = render(self.chart, self.base, {"permissions": permissions})
        self.assertEqual(resource(owned, "ServiceAccount")["metadata"]["name"], "sample")
        self.assertEqual(resource(owned, "RoleBinding")["subjects"][0]["name"], "sample")
        render(
            self.chart,
            self.base,
            {"account": "launcher", "outputs": {"token": {"ssm": "token"}}},
            success=False,
        )
        render(
            self.chart,
            self.base,
            {"permissions": [{"group": "", "resources": ["pods"], "actions": ["impersonate"]}]},
            success=False,
        )

    def test_stateful_members_have_identity_storage_and_peers(self):
        path = ROOT / "examples/service/stateful.yaml"
        docs = render(self.chart, path)
        self.assertFalse([d for d in docs if d["kind"] in ("Deployment", "PersistentVolumeClaim", "Understudy")])
        workload = resource(docs, "StatefulSet", "broker")
        spec = workload["spec"]
        self.assertEqual(spec["replicas"], 3)
        self.assertEqual(spec["serviceName"], "broker-peers")
        self.assertEqual(spec["podManagementPolicy"], "Parallel")
        self.assertEqual(spec["updateStrategy"], {"type": "RollingUpdate"})
        self.assertEqual(
            spec["persistentVolumeClaimRetentionPolicy"],
            {"whenDeleted": "Retain", "whenScaled": "Retain"},
        )
        self.assertNotIn("strategy", spec)
        self.assertEqual(
            spec["volumeClaimTemplates"],
            [
                {
                    "metadata": {"name": "data"},
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "volumeMode": "Filesystem",
                        "storageClassName": "block",
                        "resources": {"requests": {"storage": "2Gi"}},
                    },
                }
            ],
        )
        pod = spec["template"]["spec"]
        self.assertEqual(pod["terminationGracePeriodSeconds"], 120)
        self.assertNotIn("data", [v["name"] for v in pod["volumes"]])
        container = pod["containers"][0]
        self.assertIn({"name": "data", "mountPath": "/data"}, container["volumeMounts"])
        self.assertEqual(container["lifecycle"]["preStop"]["exec"]["command"], ["/bin/broker", "leave"])
        (spread,) = pod["topologySpreadConstraints"]
        self.assertEqual((spread["topologyKey"], spread["minDomains"]), ("kubernetes.io/hostname", 3))
        self.assertNotIn("matchLabelKeys", spread)
        self.assertIn("checksum/configuration", spec["template"]["metadata"]["annotations"])
        self.assertEqual(workload["metadata"]["annotations"]["reloader.stakater.com/auto"], "true")

        peers = resource(docs, "Service", "broker-peers")["spec"]
        self.assertEqual(peers["clusterIP"], "None")
        self.assertTrue(peers["publishNotReadyAddresses"])
        self.assertEqual(peers["selector"], spec["selector"]["matchLabels"])
        self.assertEqual(
            [(p["name"], p["port"]) for p in peers["ports"]],
            [("client", 4222), ("cluster", 6222), ("monitor", 8222)],
        )
        self.assertNotIn("clusterIP", resource(docs, "Service", "broker")["spec"])
        self.assertEqual(resource(docs, "PodDisruptionBudget")["spec"]["maxUnavailable"], 1)

        values = yaml.safe_load(path.read_text())
        del values["instanceStorage"]
        values["storage"]["data"]["name"] = "journal"
        values["init"] = {"prepare": {"mounts": {"data": "/data"}}}
        values["ports"]["http"] = 8080
        docs = render(self.chart, values, {"render": {"engine": "argo", "capacity": "external"}})
        spec = resource(docs, "StatefulSet")["spec"]
        (claim,) = spec["volumeClaimTemplates"]
        self.assertEqual(claim["metadata"]["name"], "journal")
        self.assertNotIn("storageClassName", claim["spec"])
        pod = spec["template"]["spec"]
        self.assertEqual(pod["containers"][0]["volumeMounts"][0]["name"], "journal")
        self.assertEqual(pod["initContainers"][0]["volumeMounts"][0]["name"], "journal")
        self.assertEqual(spec["replicas"], 3)
        port = lambda service: {p["name"]: p["port"] for p in resource(docs, "Service", service)["spec"]["ports"]}["http"]
        self.assertEqual(port("broker-peers"), 8080)
        self.assertEqual(port("broker"), 80)

        bare = render(self.chart, self.base, {"workload": "stateful"})
        self.assertNotIn("volumeClaimTemplates", resource(bare, "StatefulSet")["spec"])
        self.assertNotIn("ports", resource(bare, "Service", "sample-peers")["spec"])

    def test_stateful_rejects_what_it_cannot_honour(self):
        instance = {"storage": {"data": {"access": "instance", "size": "1Gi"}}, "mounts": {"data": "/data"}}
        for invalid in [
            instance,
            {"workload": "stateful", "storage": {"data": {"access": "instance"}}},
            {"workload": "stateful", "storage": {"data": {"access": "instance", "size": "1Gi", "retain": False}}},
            {"workload": "stateful", "disruption": {"surgeBeforeEviction": True}},
            {"workload": "stateful", "updates": {"strategy": "replace"}},
            {"workload": "stateful", "updates": {"strategy": "canary"}},
            {"workload": "stateful", **instance, "jobs": {"task": {"run": "before", "mounts": {"data": "/data"}}}},
            {
                "workload": "stateful",
                "storage": {
                    "data": {"access": "instance", "size": "1Gi"},
                    "other": {"access": "instance", "size": "1Gi", "name": "data"},
                },
            },
            {
                "workload": "stateful",
                "storage": {"data": {"temporary": True}, "other": {"access": "instance", "size": "1Gi", "name": "data"}},
            },
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.base, invalid, success=False)

    def test_telemetry_reports_from_the_main_process_only(self):
        values = {
            "telemetry": {"environment": "production", "service": "billing"},
            "environment": {"A": "1"},
            "sidecars": {"helper": {"command": ["/helper"]}},
        }
        pod = resource(render(self.chart, self.base, values), "Deployment")["spec"]["template"]["spec"]
        main, helper = pod["containers"]
        env = {e["name"]: e for e in main["env"]}
        names = [e["name"] for e in main["env"]]
        self.assertLess(names.index("HOST_IP"), names.index("OTEL_EXPORTER_OTLP_ENDPOINT"))
        self.assertEqual("http://$(HOST_IP):4318", env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"])
        self.assertIn(
            "service.name=billing,deployment.environment=production",
            env["OTEL_RESOURCE_ATTRIBUTES"]["value"],
        )
        self.assertEqual("1", env["A"]["value"])
        self.assertNotIn("env", helper)
        only = {"telemetry": {"environment": "production"}}
        pod = resource(render(self.chart, self.base, only), "Deployment")["spec"]["template"]["spec"]
        attributes = next(e for e in pod["containers"][0]["env"] if e["name"] == "OTEL_RESOURCE_ATTRIBUTES")
        self.assertIn("service.name=sample,", attributes["value"])


class DeliveryContract(unittest.TestCase):
    chart = ROOT / "charts/delivery"
    example = ROOT / "examples/delivery/platform.yaml"

    def test_environments_choose_automatic_sync_and_windows(self):
        docs = render(self.chart, self.example)
        self.assertEqual(
            {"prune": True, "selfHeal": True},
            self.expanded_spec(docs, "backend", "test")["syncPolicy"]["automated"],
        )
        self.assertNotIn("syncPolicy", self.expanded_spec(docs, "backend", "production"))
        windows = resource(docs, "AppProject", "example-test")["spec"]["syncWindows"]
        self.assertEqual(["*"], windows[0]["applications"])
        self.assertFalse(windows[0]["manualSync"])
        self.assertNotIn("syncWindows", resource(docs, "AppProject", "example-production")["spec"])
        waits = lambda stage: {
            s["retry"]["timeout"]
            for s in resource(docs, "Stage", stage)["spec"]["promotionTemplate"]["spec"]["steps"]
            if s["uses"] == "argocd-update"
        }
        self.assertEqual({"72h"}, waits("test"))
        self.assertEqual({"15m"}, waits("production"))

    def test_service_layers_sit_after_defaults_and_before_the_service_file(self):
        values = yaml.safe_load(self.example.read_text())
        values["releaseUnits"]["worker"]["services"]["worker"]["layers"] = [
            "shared/worker.yaml",
            "environments/{environment}/worker-shared.yaml",
        ]
        docs = render(self.chart, values)
        files = self.expanded_sources(docs, "worker", "test")[0]["helm"]["valueFiles"]
        self.assertEqual(
            [
                "$values/shared/worker.yaml",
                "$values/environments/test/worker-shared.yaml",
                "$values/environments/test/worker.yaml",
            ],
            [f.replace("$values/projects/example/", "$values/") for f in files[-3:]],
        )
        self.assertIn("defaults.yaml", files[-4])

    def test_one_warehouse_per_unit_and_one_stage_per_environment(self):
        docs = render(self.chart, self.example)
        warehouses = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "Warehouse"}
        self.assertEqual({"backend", "site", "worker"}, set(warehouses))
        images = lambda unit: [s["image"]["repoURL"] for s in warehouses[unit]["subscriptions"] if "image" in s]
        self.assertEqual(images("backend"), ["ghcr.io/example/backend", "ghcr.io/example/database"])
        self.assertEqual(images("site"), ["ghcr.io/example/assets", "ghcr.io/example/portal"])
        stages = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Stage"}
        self.assertEqual({"test", "production"}, set(stages))
        # One slot per unit the environment runs, each from its own Warehouse.
        slots = stages["production"]["spec"]["requestedFreight"]
        self.assertEqual([r["origin"]["name"] for r in slots], ["backend", "site", "worker"])
        self.assertTrue(all(r["sources"] == {"stages": ["test"]} for r in slots))
        values = yaml.safe_load(self.example.read_text())
        values["environments"]["production"]["units"] = {"backend": ["api", "migrations"]}
        only_backend = render(self.chart, values)
        self.assertEqual([r["origin"]["name"] for r in resource(only_backend, "Stage", "production")["spec"]["requestedFreight"]], ["backend"])
        # A promotion touches only the unit whose Freight it moves.
        steps = stages["production"]["spec"]["promotionTemplate"]["spec"]["steps"]
        gate = lambda unit: '${{ ctx.targetFreight.origin.name == "%s" }}' % unit
        updates = {s["config"]["path"]: s.get("if") for s in steps if s["uses"] == "yaml-update"}
        self.assertEqual(updates, {
            "./repo/environments/production/api.yaml": gate("backend"),
            "./repo/environments/production/migrations.yaml": gate("backend"),
            "./repo/environments/production/worker.yaml": gate("worker"),
        })
        api = next(s for s in steps if s["uses"] == "yaml-update" and s["config"]["path"].endswith("/api.yaml"))
        self.assertEqual(api["config"]["updates"][0]["value"], '${{ imageFrom("ghcr.io/example/backend", warehouse("backend")).Digest }}')
        syncs = [(s["config"]["apps"][0]["name"], s["if"]) for s in steps if s["uses"] == "argocd-update"]
        self.assertEqual(syncs, [("example-%s-production" % u, gate(u)) for u in ["backend", "site", "worker"]])
        self.assertTrue(all("if" not in s for s in steps if s["uses"] in ("git-commit", "git-push")))
        # Health must not pin the shared branch to one promotion's commit.
        self.assertTrue(all("sources" not in a for s in steps if s["uses"] == "argocd-update" for a in s["config"]["apps"]))
        self.assertFalse([d for d in docs if d["kind"] == "PromotionTask"])
        app = resource(docs, "ApplicationSet", "example-backend")["spec"]["template"]
        self.assertEqual(app["metadata"]["annotations"]["kargo.akuity.io/authorized-stage"], "example:{{ .environment }}")
        ignores = self.expanded_spec(docs, "worker", "production")["ignoreDifferences"]
        self.assertFalse(any("/spec/replicas" in rule.get("jsonPointers", []) for rule in ignores))

    def test_stage_colors_follow_the_first_matching_rule(self):
        rules = {"stageColors": [{"match": "^prod", "color": "red"}, {"match": "^(test|prod)", "color": "green"}]}
        stages = {d["metadata"]["name"]: d for d in render(self.chart, self.example, rules) if d["kind"] == "Stage"}
        color = lambda s: s["metadata"].get("annotations", {}).get("kargo.akuity.io/color")
        self.assertEqual(color(stages["test"]), "green")
        self.assertEqual(color(stages["production"]), "red")
        unmatched = render(self.chart, self.example, {"stageColors": [{"match": "^staging", "color": "yellow"}]})
        self.assertTrue(all("annotations" not in d["metadata"] for d in unmatched if d["kind"] == "Stage"))

    def test_git_values_promote_files_at_the_freight_commit(self):
        docs = render(self.chart, self.example)
        warehouse = resource(docs, "Warehouse", "site")["spec"]
        self.assertIn(
            {"git": {"repoURL": "https://github.com/example/web.git", "branch": "main", "commitSelectionStrategy": "NewestFromBranch", "discoveryLimit": 20}},
            warehouse["subscriptions"],
        )
        self.assertEqual(
            warehouse["freightCreationCriteria"]["expression"],
            "imageFrom('ghcr.io/example/portal').Tag == commitFrom('https://github.com/example/web.git').ID[0:7]",
        )
        stage = resource(docs, "Stage", "test")["spec"]["promotionTemplate"]["spec"]
        self.assertEqual(stage["vars"], [{"name": "stage", "value": "test"}])
        steps = stage["steps"]
        clone = next(s for s in steps if s["uses"] == "git-clone" and s["config"]["repoURL"] == "https://github.com/example/web.git")
        self.assertEqual(clone["if"], '${{ ctx.targetFreight.origin.name == "site" }}')
        self.assertEqual(clone["config"]["checkout"], [{"commit": '${{ commitFrom("https://github.com/example/web.git", warehouse("site")).ID }}', "path": "./sources/site-0"}])
        parse = next(s for s in steps if s.get("as") == "read-portal-config")
        self.assertEqual(parse["uses"], "json-parse")
        self.assertEqual(parse["config"]["path"], "./sources/site-0/configs/${{ vars.stage }}/portal.json")
        self.assertEqual(parse["config"]["outputs"], [{"name": "value", "fromExpression": "$env"}])
        theme = next(s for s in steps if s.get("as") == "read-assets-source")
        self.assertEqual(theme["config"]["outputs"][0]["fromExpression"], "theme")
        writes = {s["config"]["path"]: s["config"]["contents"] for s in steps if s["uses"] == "file-write"}
        # One write carries the configuration and the digests: yaml-update cannot create keys a rewrite removed.
        self.assertEqual(
            writes["./repo/environments/test/portal.yaml"],
            '${{ asYAML({"artifact": {"digest": imageFrom("ghcr.io/example/portal", warehouse("site")).Digest}, '
            '"config": outputs["read-portal-config"].value}) }}',
        )
        owned = [s["uses"] for s in steps if s["config"].get("path") == "./repo/environments/test/portal.yaml"]
        self.assertEqual(owned, ["file-write"])
        files = self.expanded_sources(docs, "site", "test")[0]["helm"]["valueFiles"]
        self.assertEqual(files[-1], "$values/environments/test/assets.yaml")
        self.assertFalse([f for f in files if "promoted" in f])

    def test_warehouse_uses_supported_tag_selection(self):
        # Kargo >= 1.11 rejects the deprecated allowTags field at discovery time.
        docs = render(self.chart, self.example)
        subscriptions = [s for d in docs if d["kind"] == "Warehouse" for s in d["spec"]["subscriptions"]]
        filters = {s["image"]["repoURL"]: s["image"]["allowTagsRegexes"] for s in subscriptions if "image" in s}
        self.assertTrue(all("allowTags" not in s.get("image", {}) for s in subscriptions))
        self.assertEqual(filters["ghcr.io/example/backend"], [r"^v?[0-9]+\.[0-9]+\.[0-9]+$"])
        self.assertEqual(filters["ghcr.io/example/worker"], [r"^[0-9a-f]{7}$"])
        render(
            self.chart,
            self.example,
            {"releaseUnits": {"worker": {"services": {"worker": {"images": {"image.digest": "ghcr.io/example/backend"}}}}}},
            success=False,
        )

    def test_vendor_tag_fields_remain_digest_pinned_in_both_promotion_paths(self):
        values = yaml.safe_load(self.example.read_text())
        service = values["releaseUnits"]["backend"]["services"]["api"]
        service["images"] = {"plugin.image.tag": "ghcr.io/example/backend"}
        expression = 'imageFrom("ghcr.io/example/backend", warehouse("backend"))'
        pinned = f'{expression}.Tag + "@" + {expression}.Digest'
        steps = resource(render(self.chart, values), "Stage", "test")["spec"]["promotionTemplate"]["spec"]["steps"]
        update = next(s for s in steps if s["uses"] == "yaml-update" and s["config"]["path"].endswith("/api.yaml"))
        self.assertEqual(update["config"]["updates"], [{"key": "plugin.image.tag", "value": "${{ " + pinned + " }}"}])
        self.assertEqual(update["if"], '${{ ctx.targetFreight.origin.name == "backend" }}')
        service["gitValues"] = {"config": {"repository": "https://github.com/example/backend.git", "path": "config.yaml"}}
        steps = resource(render(self.chart, values), "Stage", "test")["spec"]["promotionTemplate"]["spec"]["steps"]
        write = next(s for s in steps if s["uses"] == "file-write" and s["config"]["path"].endswith("/api.yaml"))
        self.assertIn('"plugin": {"image": {"tag": ' + pinned + '}}', write["config"]["contents"])
        self.assertEqual(write["if"], update["if"])

    def test_image_paths_may_select_list_entries_by_position(self):
        values = yaml.safe_load(self.example.read_text())
        service = values["releaseUnits"]["backend"]["services"]["api"]
        service["images"] = {"deployments.0.image.tag": "ghcr.io/example/backend"}
        steps = resource(render(self.chart, values), "Stage", "test")["spec"]["promotionTemplate"]["spec"]["steps"]
        update = next(s for s in steps if s["uses"] == "yaml-update" and s["config"]["path"].endswith("/api.yaml"))
        self.assertEqual([u["key"] for u in update["config"]["updates"]], ["deployments.0.image.tag"])
        service["gitValues"] = {"config": {"repository": "https://github.com/example/backend.git", "path": "config.yaml"}}
        render(self.chart, values, success=False)
        del service["gitValues"]
        service["images"] = {"0.image.tag": "ghcr.io/example/backend"}
        render(self.chart, values, success=False)

    def test_unknown_references_cycles_and_exclusions(self):
        for invalid in [
            {"environments": {"production": {"upstream": ["missing"]}}},
            {"environments": {"test": {"upstream": ["production"]}}},
            {"environments": {"production": {"charts": {"service": None}}}},
            {
                "releaseUnits": {
                    "worker": {"services": {"worker": {"chart": "missing"}}}
                }
            },
        ]:
            with self.subTest(invalid=invalid):
                render(self.chart, self.example, invalid, success=False)
        values = yaml.safe_load(self.example.read_text())
        values["environments"]["production"]["units"] = {"backend": ["api", "migrations"]}
        docs = render(self.chart, values)
        production = resource(docs, "Stage", "production")["spec"]["promotionTemplate"]["spec"]["steps"]
        self.assertEqual(
            [a["name"] for a in next(s for s in production if s["uses"] == "argocd-update")["config"]["apps"]],
            ["example-backend-production"],
        )

    def test_service_membership_filters_sources_settings_and_promotion(self):
        values = yaml.safe_load(self.example.read_text())
        values["environments"]["production"]["units"] = {
            "backend": ["migrations"], "site": ["assets"],
        }
        values["releaseUnits"]["site"]["services"]["portal"]["gitValues"]["config"]["repository"] = "https://github.com/example/portal.git"
        docs = render(self.chart, values)
        sources = self.expanded_sources(docs, "backend", "production")
        self.assertEqual([s["helm"]["releaseName"] for s in sources if "helm" in s], ["migrations"])
        self.assertFalse(any(r.get("name") == "api" for r in self.expanded_spec(docs, "backend", "production")["ignoreDifferences"]))
        sources = self.expanded_sources(docs, "site", "production")
        self.assertEqual([s["helm"]["releaseName"] for s in sources if "helm" in s], ["assets"])
        stage = resource(docs, "Stage", "production")["spec"]
        self.assertEqual([r["origin"]["name"] for r in stage["requestedFreight"]], ["backend", "site"])
        steps = stage["promotionTemplate"]["spec"]["steps"]
        writes = [s["config"]["path"] for s in steps if s["uses"] in ("yaml-update", "file-write")]
        self.assertEqual(writes, ["./repo/environments/production/migrations.yaml", "./repo/environments/production/assets.yaml"])
        clones = [s["config"]["repoURL"] for s in steps if s["uses"] == "git-clone"]
        self.assertEqual(clones, ["https://github.com/example/platform.git", "https://github.com/example/web.git"])
        self.assertFalse(any(s.get("as") == "read-portal-config" for s in steps))
        self.assertEqual(len([s for s in steps if s["uses"] == "git-commit"]), 1)
        self.assertEqual(len([s for s in steps if s["uses"] == "argocd-update"]), 2)
        test_sources = self.expanded_sources(docs, "site", "test")
        self.assertEqual([s["helm"]["releaseName"] for s in test_sources if "helm" in s], ["assets", "portal"])
        warehouse = resource(docs, "Warehouse", "site")["spec"]["subscriptions"]
        self.assertEqual(len([s for s in warehouse if "image" in s]), 2)
        self.assertIn("https://github.com/example/portal.git", [s["git"]["repoURL"] for s in warehouse if "git" in s])

    def test_membership_is_explicit_and_validated(self):
        for units in [None, [], ["backend"], {}, {"missing": ["api"]},
                      {"backend": []}, {"backend": ["api", "api"]},
                      {"backend": ["missing"]}, {"backend": ["portal"]}]:
            with self.subTest(units=units):
                values = yaml.safe_load(self.example.read_text())
                values["environments"]["production"]["units"] = units
                render(self.chart, values, success=False)
        values = yaml.safe_load(self.example.read_text())
        del values["environments"]["production"]["units"]
        render(self.chart, values, success=False)
        values = yaml.safe_load(self.example.read_text())
        del values["environments"]["test"]["units"]["worker"]
        error = render(self.chart, values, success=False)
        self.assertIn("upstream test does not deploy unit worker", error)

    def test_unselected_catalog_entries_do_not_change_installations(self):
        values = yaml.safe_load(self.example.read_text())
        before = render(self.chart, values)
        values["releaseUnits"]["backend"]["services"]["optional"] = {
            "chart": "proxy", "images": {"image.digest": "ghcr.io/example/backend"},
            "capacityTargets": [{"name": "optional", "kind": "Deployment"}],
        }
        after = render(self.chart, values)
        for env in values["environments"]:
            self.assertEqual(self.expanded_spec(before, "backend", env), self.expanded_spec(after, "backend", env))
            self.assertEqual(resource(before, "Stage", env), resource(after, "Stage", env))
        for env in values["environments"].values():
            env["units"] = {"backend": ["api", "migrations"]}
            del env["charts"]["proxy"]
            del env["charts"]["webapp"]
        docs = render(self.chart, values)
        self.assertEqual([d["metadata"]["name"] for d in docs if d["kind"] == "ApplicationSet"], ["example-backend"])
        self.assertEqual([s["helm"]["releaseName"] for s in self.expanded_sources(docs, "backend", "test") if "helm" in s], ["api", "migrations"])

    def expanded_spec(self, docs, unit, environment):
        appset = resource(docs, "ApplicationSet", f"example-{unit}")
        element = next(
            e for e in appset["spec"]["generators"][0]["list"]["elements"]
            if e["environment"] == environment
        )
        result = subprocess.run(
            ["go", "run", str(ROOT / "tests/expand_templates.go")],
            input=json.dumps({"template": {"patch": appset["spec"]["templatePatch"]}, "elements": [element]}),
            text=True,
            capture_output=True,
            check=True,
        )
        return yaml.safe_load(json.loads(result.stdout)[0]["patch"])["spec"]

    def test_externally_scaled_environments_ignore_replicas(self):
        docs = render(self.chart, self.example)
        replicas = lambda spec: [r for r in spec["ignoreDifferences"] if r.get("jsonPointers") == ["/spec/replicas"] and "name" not in r]
        test = self.expanded_spec(docs, "backend", "test")
        self.assertEqual({r["kind"] for r in replicas(test)}, {"Deployment", "StatefulSet", "Rollout"})
        self.assertTrue(any(r.get("name") == "api" for r in test["ignoreDifferences"]))
        self.assertFalse(replicas(self.expanded_spec(docs, "backend", "production")))
        capacity = lambda env: [p["value"] for p in self.expanded_sources(docs, "backend", env)[0]["helm"]["parameters"] if p["name"] == "render.capacity"]
        self.assertEqual(capacity("test"), ["external"])
        self.assertEqual(capacity("production"), [])
        project = resource(docs, "AppProject", "example-test")
        self.assertEqual(project["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "-10")

    def expanded_sources(self, docs, unit, environment):
        appset = resource(docs, "ApplicationSet", f"example-{unit}")
        element = next(
            e for e in appset["spec"]["generators"][0]["list"]["elements"]
            if e["environment"] == environment
        )
        result = subprocess.run(
            ["go", "run", str(ROOT / "tests/expand_templates.go")],
            input=json.dumps({"template": {"patch": appset["spec"]["templatePatch"]}, "elements": [element]}),
            text=True,
            capture_output=True,
            check=True,
        )
        return yaml.safe_load(json.loads(result.stdout)[0]["patch"])["spec"]["sources"]

    def test_layers_sit_between_service_and_environment_files(self):
        docs = render(self.chart, self.example)
        api = self.expanded_sources(docs, "backend", "test")[0]
        self.assertEqual(api["targetRevision"], "0.1.0")
        self.assertEqual(
            api["helm"]["valueFiles"],
            [
                "$values/services/api.yaml",
                "$values/stages/test.yaml",
                "$values/environments/test/defaults.yaml",
                "$values/environments/test/api.yaml",
            ],
        )
        production = self.expanded_sources(docs, "backend", "production")[0]
        self.assertEqual(len(production["helm"]["valueFiles"]), 3)
        render(
            self.chart,
            self.example,
            {"environments": {"test": {"layers": ["../outside.yaml"]}}},
            success=False,
        )

    def test_units_without_images_are_configuration(self):
        docs = render(self.chart, self.example)
        self.assertFalse(
            [s for s in resource(docs, "Stage", "test")["spec"]["promotionTemplate"]["spec"]["steps"] if "edge" in json.dumps(s)]
        )
        edge = resource(docs, "ApplicationSet", "example-edge")["spec"]["template"]
        self.assertTrue(edge["spec"]["syncPolicy"]["automated"]["selfHeal"])
        self.assertNotIn("annotations", edge["metadata"])
        backend = resource(docs, "ApplicationSet", "example-backend")["spec"]["template"]
        self.assertNotIn("automated", backend["spec"]["syncPolicy"])

    def test_shared_values_reach_only_service_chart_sources(self):
        docs = render(self.chart, self.example)
        proxy = self.expanded_sources(docs, "edge", "test")[0]
        self.assertEqual(
            proxy["helm"]["valueFiles"],
            ["$values/services/edge-proxy.yaml", "$values/environments/test/edge-proxy.yaml"],
        )
        self.assertNotIn("parameters", proxy["helm"])

    def test_environment_values_deploy_the_environment_chart(self):
        docs = render(self.chart, self.example)
        app = resource(docs, "Application", "example-test-environment")
        self.assertEqual(app["spec"]["source"]["chart"], "environment")
        self.assertEqual(app["spec"]["source"]["targetRevision"], "0.1.0")
        self.assertEqual(app["spec"]["source"]["helm"]["valuesObject"]["namespace"], "example-test")
        self.assertTrue(app["spec"]["syncPolicy"]["automated"]["selfHeal"])
        self.assertEqual(
            resource(docs, "AppProject", "example-test")["spec"]["clusterResourceWhitelist"],
            [{"group": "mitis.cloud", "kind": "Environment"}],
        )
        self.assertEqual(
            resource(docs, "AppProject", "example-production")["spec"]["clusterResourceWhitelist"], []
        )
        self.assertFalse(
            [d for d in docs if d["kind"] == "Application" and d["metadata"]["name"] == "example-production-environment"]
        )
        render(
            self.chart,
            self.example,
            {"environments": {"test": {"charts": {"environment": None}}}},
            success=False,
        )

    def test_operator_permissions_are_explicit_and_environment_scoped(self):
        grants = [
            {"group": "apiextensions.k8s.io", "kind": "CustomResourceDefinition"},
            {"group": "rbac.authorization.k8s.io", "kind": "ClusterRole"},
        ]
        docs = render(self.chart, self.example, {"environments": {"test": {"clusterResources": grants}}})
        self.assertEqual(
            resource(docs, "AppProject", "example-test")["spec"]["clusterResourceWhitelist"],
            [{"group": "mitis.cloud", "kind": "Environment"}] + grants,
        )
        self.assertEqual(resource(docs, "AppProject", "example-production")["spec"]["clusterResourceWhitelist"], [])
        for grant in [{"group": "*", "kind": "ClusterRole"}, {"group": "rbac.authorization.k8s.io", "kind": "*"}]:
            render(self.chart, self.example, {"environments": {"test": {"clusterResources": [grant]}}}, success=False)

    def test_package_and_lint(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(
                ["helm", "package", str(self.chart), "-d", directory],
                check=True,
                capture_output=True,
            )
            package = next(Path(directory).glob("*.tgz"))
            self.assertEqual(
                render(self.chart, self.example), render(package, self.example)
            )
            subprocess.run(
                ["helm", "lint", "--strict", str(package), "-f", str(self.example)],
                check=True,
                capture_output=True,
            )


if __name__ == "__main__":
    unittest.main()
