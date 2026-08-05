import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET

def send_tally_request(host, port, req_body, timeout=300):
    url = f"http://{host}:{port}"
    req = urllib.request.Request(url, data=req_body.encode('utf-8'), headers={'Content-Type': 'application/xml'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode('utf-8', errors='replace')
    except Exception as e:
        raise Exception(f"Failed to communicate with Tally at {url}: {str(e)}")

def get_active_companies(host, port):
    req_body = '''<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>Company</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
    </DESC>
  </BODY>
</ENVELOPE>'''
    
    xml_data = send_tally_request(host, port, req_body, timeout=10)
    
    companies = []
    try:
        root = ET.fromstring(xml_data)
        for company in root.iter('COMPANY'):
            names = []
            for name_list in company.iter('NAME.LIST'):
                for name_node in name_list.iter('NAME'):
                    if name_node.text:
                        names.append(name_node.text.strip())
            
            if not names:
                for name_node in company.iter('NAME'):
                    if name_node.text:
                        names.append(name_node.text.strip())
            
            if names:
                name = names[0]
                if name and name not in companies:
                    companies.append(name)
    except:
        pass
    return companies

def fetch_masters(host, port, company):
    req_body = f'''<ENVELOPE>
      <HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER>
      <BODY>
        <EXPORTDATA>
          <REQUESTDESC>
            <REPORTNAME>List of Accounts</REPORTNAME>
            <STATICVARIABLES>
              <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
              <SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>
              <ACCOUNTTYPE>All Masters</ACCOUNTTYPE>
            </STATICVARIABLES>
          </REQUESTDESC>
        </EXPORTDATA>
      </BODY>
    </ENVELOPE>'''
    return send_tally_request(host, port, req_body, timeout=300)

def fetch_vouchers(host, port, company, from_date, to_date):
    import datetime
    import os
    import re
    from lxml import etree
    
    start_dt = datetime.datetime.strptime(from_date, '%Y%m%d')
    end_dt = datetime.datetime.strptime(to_date, '%Y%m%d')
    
    target_vtypes = set(["Sales", "Credit Note"])
    
    import re
    safe_company = re.sub(r'[^a-zA-Z0-9_]', '_', company)
    masters_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"temp_masters_{safe_company}.xml")
    if os.path.exists(masters_path):
        try:
            with open(masters_path, "r", encoding="utf-16") as f:
                master_xml = f.read()
            master_xml = re.sub(r'<\?xml[^?]*\?>', '', master_xml, count=1).encode('utf-8', errors='replace')
            root = etree.fromstring(master_xml, etree.XMLParser(recover=True, huge_tree=True))
            vt_map = {}
            reserved_map = {}
            orig_case = {}
            for vt in root.iter("VOUCHERTYPE"):
                name = vt.get("NAME") or vt.findtext("NAME")
                parent = vt.findtext("PARENT") or ""
                reserved = vt.get("RESERVEDNAME") or vt.findtext("RESERVEDNAME") or ""
                if name:
                    n_u = name.strip().upper()
                    orig_case[n_u] = name.strip()
                    vt_map[n_u] = parent.strip().upper() if parent else reserved.strip().upper()
                    reserved_map[n_u] = reserved.strip().upper()

            for n_u in vt_map:
                curr = n_u
                seen = set()
                while curr in vt_map and curr not in seen:
                    seen.add(curr)
                    p = vt_map[curr]
                    r = reserved_map.get(curr, "")
                    if p in ["SALES", "CREDIT NOTE", "SALES(M)", "CREDIT NOTE(M)", "CNOTE"] or r in ["SALES", "CREDIT NOTE", "SALES(M)", "CREDIT NOTE(M)", "CNOTE"]:
                        target_vtypes.add(orig_case.get(n_u, n_u))
                        break
                    if not p:
                        break
                    curr = p
            print(f"Discovered {len(target_vtypes)} custom Sales/Credit Note voucher types.")
        except Exception as e:
            print(f"Warning: Failed to parse custom voucher types from masters: {e}")
    
    current_dt = start_dt
    while current_dt <= end_dt:
        d_str = current_dt.strftime('%Y%m%d')
        
        for v_type in sorted(list(target_vtypes)):
            req_body = f'''<ENVELOPE>
              <HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER>
              <BODY>
                <EXPORTDATA>
                  <REQUESTDESC>
                    <REPORTNAME>Voucher Register</REPORTNAME>
                    <STATICVARIABLES>
                      <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                      <SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>
                      <VoucherTypeName>{v_type}</VoucherTypeName>
                      <SVFromDate TYPE="Date">{d_str}</SVFromDate>
                      <SVToDate TYPE="Date">{d_str}</SVToDate>
                      <EXPLODEALLLEVELS>Yes</EXPLODEALLLEVELS>
                    </STATICVARIABLES>
                  </REQUESTDESC>
                </EXPORTDATA>
              </BODY>
            </ENVELOPE>'''
            
            try:
                # Increased timeout to 5 minutes (300s) because Daybook/Voucher Register can be massive
                yield send_tally_request(host, port, req_body, timeout=300)
            except Exception as e:
                print(f"Warning: Failed to fetch {v_type} vouchers for {d_str}: {e}")
        
        current_dt += datetime.timedelta(days=1)
