"""Mock SAP PI/PO S45 Integration Directory for testing PIPO2CPI's Get scenarios button.

Serves the same read-only SOAP services the app calls on a real PI/PO 7.50 system:
  /IntegratedConfigurationInService/IntegratedConfigurationInImplBean  (Query + Read)
  /CommunicationChannelInService/CommunicationChannelInImplBean        (Read)

Run:   python testdata/mock_s45.py            (listens on http://127.0.0.1:8099)
Then set in .env:
  PIPO_BASE_URL=http://127.0.0.1:8099
  PIPO_USER=mock_api_user
  PIPO_PASSWORD=mock-pass-123
All data below is fake test data. The channel passwords exist only to prove the app redacts them.
"""
import base64
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ICO_PATH = "/IntegratedConfigurationInService/IntegratedConfigurationInImplBean"
CHANNEL_PATH = "/CommunicationChannelInService/CommunicationChannelInImplBean"
USER, PASSWORD = "mock_api_user", "mock-pass-123"

# Each test scenario (ICo):
#   key (sender interface) -> dict with list keys + details used by the Read operations
SCENARIOS = {
    # 1. Point-to-Point synchronous SOAP -> SOAP (the example from the team's migration doc)
    "MaterialERPAvailabilityQueryResponse_Out": {
        "sender_party": "", "sender_component": "BS_SRC_CL100",
        "namespace": "urn:example.com:MarketingBusiness:GlobalDataTypes",
        "description": "Material availability check from the source system to ERP",
        "qos": "BestEffort", "sender_channel": "CC_SOAP_Sender_MatAvail", "conditions": False,
        "receivers": [("BS_ERP_CL300", "MaterialAvailability_In", "OM_MaterialAvailability", "CC_SOAP_Receiver_ERP")],
    },
    # 2. Asynchronous IDoc -> SFTP file (point-to-point, exactly once)
    "TT75_Out": {
        "sender_party": "", "sender_component": "A17CLNT300",
        "namespace": "urn:example.com:SALES_ERP_TT:OTD",
        "description": "Order-to-delivery status from ERP A17 to the transport tool over SFTP",
        "qos": "ExactlyOnce", "sender_channel": "CC_IDOC_Sender_A17", "conditions": False,
        "receivers": [("BS_TT_FILE", "TT75_In", "OM_TT75_to_CSV", "CC_SFTP_Receiver_TT")],
    },
    # 3. Content-based routing: AS2 partner orders -> ERP (IDoc) or WMS (JDBC)
    "OrderCreate_Out": {
        "sender_party": "PARTNER_X", "sender_component": "BS_EDI_GW", "namespace": "urn:partner:orders",
        "description": "Partner orders routed to ERP or WMS by order type",
        "qos": "ExactlyOnce", "sender_channel": "CC_AS2_Sender_Orders", "conditions": True,
        "receivers": [("BS_ERP_CL300", "ORDERS.ORDERS05", "OM_Order_to_ORDERS05", "CC_IDOC_Receiver_ERP"),
                      ("BS_WMS", "WarehouseOrder_In", "", "CC_JDBC_Receiver_WMS")],
    },
}

# channel -> (adapter, direction, transport protocol, message protocol, adapter attributes)
CHANNELS = {
    "CC_SOAP_Sender_MatAvail": ("SOAP", "Sender", "HTTP", "SOAP 1.1", {"XMBWS.DefaultSOAPAction": "query"}),
    "CC_SOAP_Receiver_ERP": ("SOAP", "Receiver", "HTTP", "SOAP 1.1",
                             {"XMBWS.TargetURL": "http://erp-host:8000/sap/bc/srt/xip/sap/matavail",
                              "XMBWS.User": "RFC_PI_USER", "XMBWS.Password": "fake-secret-1", "XMBWS.Timeout": "60000"}),
    "CC_IDOC_Sender_A17": ("IDoc_AAE", "Sender", "HTTP", "IDoc", {"rfc.programId": "PI_IDOC_A17"}),
    "CC_SFTP_Receiver_TT": ("SFTP", "Receiver", "SFTP", "File",
                            {"sftp.host": "tt-sftp.example.local", "sftp.port": "22", "sftp.directory": "/in/tt75",
                             "sftp.fileName": "TT75_%timestamp%.csv", "sftp.password": "fake-secret-2"}),
    "CC_AS2_Sender_Orders": ("AS2", "Sender", "HTTP", "AS2", {"as2.privateKeyAlias": "partner_key"}),
    "CC_IDOC_Receiver_ERP": ("IDoc_AAE", "Receiver", "HTTP", "IDoc",
                             {"rfc.client": "300", "rfc.destination": "ERP_CL300", "rfc.password": "fake-secret-3"}),
    "CC_JDBC_Receiver_WMS": ("JDBC", "Receiver", "JDBC 2.0", "XML SQL Format",
                             {"jdbc.url": "jdbc:sqlserver://wms-db:1433;databaseName=WMS", "jdbc.dbPassword": "fake-secret-4"}),
}

ENV = ('<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"><SOAP-ENV:Body>'
       '<rpl:{op} xmlns:rpl="http://sap.com/xi/BASIS">{body}</rpl:{op}></SOAP-ENV:Body></SOAP-ENV:Envelope>')


def _id(tag, **kv):
    return f"<{tag}>" + "".join(f"<{k}>{v}</{k}>" for k, v in kv.items()) + f"</{tag}>"


def query_xml():
    items = "".join(
        f"<IntegratedConfigurationID><SenderPartyID>{s['sender_party']}</SenderPartyID>"
        f"<SenderComponentID>{s['sender_component']}</SenderComponentID><InterfaceName>{name}</InterfaceName>"
        f"<InterfaceNamespace>{s['namespace']}</InterfaceNamespace><ReceiverPartyID></ReceiverPartyID>"
        f"<ReceiverComponentID></ReceiverComponentID></IntegratedConfigurationID>"
        for name, s in SCENARIOS.items())
    return ENV.format(op="IntegratedConfigurationQueryResponse", body=items)


def ico_read_xml(interface):
    s = SCENARIOS.get(interface)
    if not s:
        return ENV.format(op="IntegratedConfigurationReadResponse", body="")
    rcvs = s["receivers"]
    rif = "".join(
        f"<ReceiverInterfaces>{_id('Receiver', PartyID='', ComponentID=rc)}<ReceiverInterfaceRule>"
        + (f"<Mapping><Name>{m}</Name><Namespace>urn:x</Namespace></Mapping>" if m else "")
        + f"<Interface><Name>{ri}</Name><Namespace>urn:x</Namespace></Interface></ReceiverInterfaceRule>"
        f"<QualityOfService>{s['qos']}</QualityOfService></ReceiverInterfaces>" for rc, ri, m, ch in rcvs)
    receivers = "<Receivers>" + "".join(
        f"<ReceiverRule>{_id('Receiver', PartyID='', ComponentID=rc)}"
        + ("<Condition><AtomicConditionBlock><AtomicCondition><LeftExtractor><Value>/Order/Type</Value></LeftExtractor>"
           f"<Operator>EQ</Operator><RightExtractor><Value>{'STD' if i == 0 else 'WMS'}</Value></RightExtractor>"
           "</AtomicCondition></AtomicConditionBlock></Condition>" if s["conditions"] else "")
        + "</ReceiverRule>" for i, (rc, ri, m, ch) in enumerate(rcvs)) + "</Receivers>"
    outbound = "".join(
        f"<OutboundProcessing>{_id('Receiver', PartyID='', ComponentID=rc)}"
        f"<ReceiverInterface><Name>{ri}</Name></ReceiverInterface>"
        f"{_id('CommunicationChannel', PartyID='', ComponentID=rc, ChannelID=ch)}</OutboundProcessing>"
        for rc, ri, m, ch in rcvs)
    body = (f'<IntegratedConfiguration><Description><Value languageCode="EN">{s["description"]}</Value></Description>'
            f"<InboundProcessing>{_id('CommunicationChannel', PartyID='', ComponentID=s['sender_component'], ChannelID=s['sender_channel'])}"
            f"</InboundProcessing>{receivers}{rif}{outbound}</IntegratedConfiguration>")
    return ENV.format(op="IntegratedConfigurationReadResponse", body=body)


def channel_read_xml(req_body):
    out = ""
    for comp, ch in re.findall(r"<ComponentID>(.*?)</ComponentID><ChannelID>(.*?)</ChannelID>", req_body):
        if ch not in CHANNELS:
            continue
        adapter, direction, tp, mp, attrs = CHANNELS[ch]
        out += (f"<CommunicationChannel>{_id('CommunicationChannelID', PartyID='', ComponentID=comp, ChannelID=ch)}"
                f"<AdapterMetadata><Name>{adapter}</Name><Namespace>http://sap.com/xi/XI/System</Namespace></AdapterMetadata>"
                f"<Direction>{direction}</Direction><TransportProtocol>{tp}</TransportProtocol>"
                f"<MessageProtocol>{mp}</MessageProtocol>"
                + "".join(f"<AdapterSpecificAttribute><Name>{k}</Name><Value>{v}</Value></AdapterSpecificAttribute>"
                          for k, v in attrs.items())
                + "</CommunicationChannel>")
    return ENV.format(op="CommunicationChannelReadResponse", body=out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("mock S45: " + fmt % args + "\n")

    def _send(self, code, body, ctype="text/xml; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
        if self.path not in (ICO_PATH, CHANNEL_PATH):
            return self._send(404, "<html>Not found</html>", "text/html")
        expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        if self.headers.get("Authorization") != expected:
            return self._send(401, "<html>Unauthorized</html>", "text/html")
        if self.path == CHANNEL_PATH and "CommunicationChannelReadRequest" in body:
            return self._send(200, channel_read_xml(body))
        if self.path == ICO_PATH and "IntegratedConfigurationReadRequest" in body:
            m = re.search(r"<InterfaceName>(.*?)</InterfaceName>", body)
            return self._send(200, ico_read_xml(m.group(1) if m else ""))
        if self.path == ICO_PATH and "IntegratedConfigurationQueryRequest" in body:
            return self._send(200, query_xml())
        self._send(500, '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/">'
                        '<SOAP-ENV:Body><SOAP-ENV:Fault><faultstring>Unknown operation</faultstring>'
                        '</SOAP-ENV:Fault></SOAP-ENV:Body></SOAP-ENV:Envelope>')


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    print(f"Mock S45 PI/PO listening on http://127.0.0.1:{port} ({len(SCENARIOS)} scenarios)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
