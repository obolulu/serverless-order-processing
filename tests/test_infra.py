"""Text checks of infra/main.bicep. Bicep is not installed, so it is not compiled here."""

import re
from pathlib import Path

import pytest

BICEP = (Path(__file__).resolve().parent.parent / "infra" / "main.bicep").read_text(encoding="utf-8")
# Comments removed, so that an explanation never satisfies or breaks a check.
CODE = re.sub(r"(?m)^\s*//.*$", "", BICEP)

RESOURCES = dict(re.findall(r"(?ms)^resource (\w+) '[^']+' = \{\n(.*?)^\}", CODE))


def test_brackets_are_balanced():
    text = re.sub(r"'(?:\\.|[^'\\\n])*'", "''", CODE)
    for opening, closing in ("{}", "[]", "()"):
        assert text.count(opening) == text.count(closing), opening


def test_parameters():
    params = dict(re.findall(r"(?m)^param (\w+) (.*)$", CODE))

    assert set(params) == {"prefix", "location", "adminLogin", "adminObjectId", "clientIp",
                           "reportSchedule", "reportEnabled"}
    assert params["reportSchedule"].endswith("= 'nightly'")
    assert params["reportEnabled"] == "bool = false"


def test_outputs():
    assert re.findall(r"(?m)^output (\w+)", CODE) == [
        "functionAppName", "dataStorageAccountName", "sqlServerName", "databaseName"]
    assert not re.search(r"(?m)^output .*(ConnectionString|listKeys|principalId)", CODE)


def test_no_secrets_or_keys():
    assert not re.search(r"listKeys|listSas|AccountKey|SharedAccessKey|Password|PWD=|@secure", CODE,
                         re.IGNORECASE)
    assert "administratorLogin" not in CODE


def test_shared_key_access_is_off_on_both_storage_accounts():
    assert "allowSharedKeyAccess: false" in CODE
    for account in ("hostStorage", "dataStorage"):
        assert "properties: storageProperties" in RESOURCES[account]


def test_sql_is_entra_only():
    assert "azureADOnlyAuthentication: true" in RESOURCES["sqlServer"]


def test_database_uses_the_free_offer():
    for text in ("name: 'GP_S_Gen5'", "useFreeLimit: true", "freeLimitExhaustionBehavior: 'AutoPause'"):
        assert text in RESOURCES["database"]


@pytest.mark.parametrize("name", [
    "AzureWebJobsStorage__accountName", "DataStorage__queueServiceUri", "DATA_STORAGE_URL",
    "SQL_CONNECTION_STRING", "REPORT_SCHEDULE", "REPORT_ENABLED", "APPLICATIONINSIGHTS_CONNECTION_STRING"])
def test_app_setting_is_defined(name):
    assert f"name: '{name}'" in RESOURCES["functionApp"]


@pytest.mark.parametrize("name", [
    "FUNCTIONS_WORKER_RUNTIME", "FUNCTIONS_EXTENSION_VERSION", "WEBSITE_RUN_FROM_PACKAGE",
    "WEBSITE_CONTENTSHARE", "WEBSITE_CONTENTAZUREFILECONNECTIONSTRING", "linuxFxVersion"])
def test_setting_that_flex_forbids_is_absent(name):
    assert name not in CODE


def test_sql_connection_string():
    [value] = re.findall(r"value: '(Driver=.*)'", CODE)

    assert "{ODBC Driver 18 for SQL Server}" in value and "Authentication=ActiveDirectoryMsi" in value
    assert "Encrypt=yes" in value


def test_schedule_expressions_and_switch():
    assert "nightly: '0 0 20 * * *'" in CODE
    assert "demo: '0 */5 * * * *'" in CODE
    assert "reportEnabled ? 'true' : 'false'" in CODE


def test_flex_consumption_app():
    app = RESOURCES["functionApp"]
    assert "name: 'FC1'" in RESOURCES["plan"]
    for text in ("type: 'SystemAssigned'", "functionAppConfig", "name: 'python'", "version: '3.12'",
                 "type: 'SystemAssignedIdentity'", "instanceMemoryMB: 2048"):
        assert text in app


def test_containers_and_queues():
    for name in ("orders", "reports", "event-dead-letter", "order-events", "order-events-poison"):
        assert f"name: '{name}'" in CODE


def test_events_use_the_event_grid_schema():
    # The trigger code drops CloudEvents.
    assert "eventDeliverySchema: 'EventGridSchema'" in RESOURCES["orderUploaded"]
    assert "CloudEvent" not in CODE


def test_event_filter_is_case_sensitive_like_the_code():
    for text in (
        "includedEventTypes: [ 'Microsoft.Storage.BlobCreated' ]",
        "subjectBeginsWith: '/blobServices/default/containers/orders/blobs/incoming/'",
        "subjectEndsWith: '.json'",
        "isSubjectCaseSensitive: true",
    ):
        assert text in RESOURCES["orderUploaded"]


def test_event_delivery_and_dead_letter():
    subscription = RESOURCES["orderUploaded"]
    for text in (
        "deliveryWithResourceIdentity",
        "deadLetterWithResourceIdentity",
        "endpointType: 'StorageQueue'",
        "queueName: orderQueue.name",
        "blobContainerName: deadLetterContainer.name",
    ):
        assert text in subscription
    assert re.search(r"dependsOn: \[\s*eventSendRole\s+deadLetterRole\s*\]", subscription)
    assert "type: 'SystemAssigned'" in RESOURCES["systemTopic"]


def assignments():
    """{(principal, scope, role)} from every role assignment."""
    found = set()
    for body in RESOURCES.values():
        if "roleDefinitionId" not in body:
            continue
        scope = re.search(r"scope: (\w+)", body).group(1)
        role = re.search(r"roleDefinitions', roles\.(\w+)\)", body).group(1)
        principal = re.search(r"principalId: ([\w.]+)", body).group(1).split(".")[0]
        found.add((principal, scope, role))
    return found


def test_role_assignments_are_exactly_these():
    assert assignments() == {
        ("functionApp", "hostStorage", "blobDataOwner"),
        ("functionApp", "hostStorage", "queueDataContributor"),
        ("functionApp", "hostStorage", "tableDataContributor"),
        ("functionApp", "ordersContainer", "blobDataReader"),
        ("functionApp", "reportsContainer", "blobDataContributor"),
        ("functionApp", "orderQueue", "queueDataReader"),
        ("functionApp", "orderQueue", "queueDataMessageProcessor"),
        ("functionApp", "poisonQueue", "queueDataMessageSender"),
        ("systemTopic", "orderQueue", "queueDataMessageSender"),
        ("systemTopic", "deadLetterContainer", "blobDataContributor"),
        ("adminObjectId", "dataStorage", "blobDataContributor"),
    }


def test_role_ids():
    assert dict(re.findall(r"(\w+): '([0-9a-f]{8}-[0-9a-f-]{27})'", CODE)) == {
        "blobDataOwner": "b7e6dc6d-f1e8-4753-8033-0f276bb0955b",
        "blobDataContributor": "ba92f5b4-2d11-453d-a403-e96b0029c9fe",
        "blobDataReader": "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1",
        "queueDataContributor": "974c5e8b-45b9-4653-ba55-5f855dd0fb88",
        "queueDataReader": "19e7f393-937e-4f77-808e-94535e297925",
        "queueDataMessageProcessor": "8a0f0c08-91a1-4084-bc3d-661d67233fed",
        "queueDataMessageSender": "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a",
        "tableDataContributor": "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3",
    }
