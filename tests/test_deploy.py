import importlib.util
from pathlib import Path
from types import SimpleNamespace

DEPLOY_PATH = Path(__file__).resolve().parent.parent / "deploy" / "deploy.py"


def load_deploy():
    spec = importlib.util.spec_from_file_location("stacpipe_deploy", DEPLOY_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeExceptions:
    class ResourceNotFoundException(Exception):
        pass

    class ResourceConflictException(Exception):
        pass

    class InvalidParameterValueException(Exception):
        pass


class FakeLambda:
    def __init__(self, existing=True):
        self.exceptions = FakeExceptions
        self.existing = existing
        self.calls = []

    def get_function_url_config(self, **kwargs):
        self.calls.append(("get_function_url_config", kwargs))
        if not self.existing:
            raise FakeExceptions.ResourceNotFoundException()
        return {"FunctionUrl": "https://example.lambda-url.us-west-2.on.aws/"}

    def create_function_url_config(self, **kwargs):
        self.calls.append(("create_function_url_config", kwargs))
        return {"FunctionUrl": "https://example.lambda-url.us-west-2.on.aws/"}

    def add_permission(self, **kwargs):
        self.calls.append(("add_permission", kwargs))
        if any(name == "add_permission" for name, _ in self.calls[:-1]):
            raise FakeExceptions.ResourceConflictException()

    def get_function(self, **kwargs):
        self.calls.append(("get_function", kwargs))
        return {"Configuration": {"State": "Active", "LastUpdateStatus": "Successful", "FunctionArn": "arn:fn"}}

    def update_function_code(self, **kwargs):
        self.calls.append(("update_function_code", kwargs))

    def update_function_configuration(self, **kwargs):
        self.calls.append(("update_function_configuration", kwargs))

    def put_function_concurrency(self, **kwargs):
        self.calls.append(("put_function_concurrency", kwargs))


def test_function_url_grants_public_invoke_permission_once():
    deploy = load_deploy()
    client = FakeLambda(existing=False)
    url = deploy._function_url(client, "stacpipe")
    assert url.startswith("https://")
    create = [kwargs for name, kwargs in client.calls if name == "create_function_url_config"]
    assert create == [{"FunctionName": "stacpipe", "AuthType": "NONE", "InvokeMode": "BUFFERED"}]
    permissions = [kwargs for name, kwargs in client.calls if name == "add_permission"]
    assert len(permissions) == 1
    assert permissions[0]["Action"] == "lambda:InvokeFunctionUrl"
    assert permissions[0]["Principal"] == "*"
    assert permissions[0]["FunctionUrlAuthType"] == "NONE"

    # A second deploy finds the URL and tolerates the already-present policy statement.
    again = deploy._function_url(client, "stacpipe")
    assert again == url
    assert [name for name, _ in client.calls].count("add_permission") == 2


def test_existing_function_update_omits_create_only_architectures():
    deploy = load_deploy()
    client = FakeLambda(existing=True)
    args = SimpleNamespace(
        function="stacpipe", bucket="demo-bucket", prefix="ard", max_items=10, memory=1024, timeout=600
    )
    arn = deploy._function(client, args, "arn:aws:iam::123:role/stacpipe", {"S3Bucket": "demo-bucket", "S3Key": "k"})
    assert arn == "arn:fn"
    update_config = [kwargs for name, kwargs in client.calls if name == "update_function_configuration"]
    assert len(update_config) == 1
    assert "Architectures" not in update_config[0]
    assert update_config[0]["Handler"] == "handler.handler"
    assert update_config[0]["Environment"]["Variables"]["STACPIPE_OUTPUT_PREFIX"] == "s3://demo-bucket/ard"
    concurrency = [kwargs for name, kwargs in client.calls if name == "put_function_concurrency"]
    assert concurrency == [{"FunctionName": "stacpipe", "ReservedConcurrentExecutions": 1}]
