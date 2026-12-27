var aesUtil = Java.type('com.huawei.bmsframe.util.security.AESCipherUtil');
var aesCipher = Java.type('com.swimap.external.cbb.baseutil.AESCipher');
var JString = Java.type('java.lang.String');
var System = Java.type('java.lang.System');
var SSLClient = Java.type('com.huawei.n2000bms.tl1import.ssl.SSLClient');

var args = arguments;
var host = args.length > 0 ? args[0] : '172.25.25.250';
var port = args.length > 1 ? args[1] : '9819';
var user = args.length > 2 ? args[2] : '<U2000_USERNAME>';
var pwd  = args.length > 3 ? args[3] : '<U2000_PASSWORD>';
var mode = args.length > 4 ? args[4] : 'fast';
var portsArg = args.length > 5 ? args[5] : '';

function escJson(s) {
    if (s === null || s === undefined) return '';
    return ('' + s).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\r/g, ' ').replace(/\n/g, ' ').trim();
}

var key = aesCipher.defaultKey();
var encChars = aesUtil.encrypt(new JString(pwd).toCharArray(), key);
var encPwd = new JString(encChars);

var client = new SSLClient(user, encPwd, host, port);
if (!client.hasLogin()) {
    System.out.println('{"type":"error","error":"U2000 TL1 SSL login failed on ' + escJson(host) + ':' + escJson(port) + '"}');
    client.close();
    System.exit(1);
}

var _seq = 1;
function queryChecked(cmdPrefix, expectedTag) {
    // Huawei SSLClient can return a late packet from a previous timed-out OLT command.
    // Strictly verify ctag === expectedTag; if mismatched, retry once with a fresh ctag.
    var tag = expectedTag;
    for (var attempt = 0; attempt < 2; attempt++) {
        var r = client.getTl1ListResult(cmdPrefix + ':' + tag + '::;');
        if (r && escJson(r.get('ctag')) === tag) {
            return r;
        }
        tag = expectedTag + 'X' + (_seq++);
    }
    return null;
}

var devs = ['JEFF-HIGHTS-OLT', 'GM-OLT-5608', 'NASTP-OLT', 'OLT-HP-220', 'VERTICAL-OLT-MA5608T', 'FTTH-HO-OLT'];
var portMap = {};
if (portsArg && portsArg.length > 0) {
    var parts = portsArg.split(';');
    for (var i = 0; i < parts.length; i++) {
        var kv = parts[i].split('=');
        if (kv.length === 2 && kv[1].length > 0) {
            portMap[kv[0]] = kv[1].split(',');
        }
    }
}

for (var d = 0; d < devs.length; d++) {
    var dev = devs[d];
    var targetPorts = [];
    if (mode === 'fast' && portMap[dev] && portMap[dev].length > 0) {
        targetPorts = portMap[dev];
    } else {
        var pr = queryChecked('LST-PORT::DEV=' + dev, 'P' + d + '_' + (_seq++));
        var plist = pr ? pr.get('list') : null;
        if (plist) {
            for (var p = 0; p < plist.size(); p++) {
                var row = plist.get(p);
                var pt = '' + row.get('PT');
                if (pt.indexOf('PON') < 0 && pt.indexOf('OLT') < 0) continue;
                targetPorts.push(row.get('FN') + '/' + row.get('SN') + '/' + row.get('PN'));
            }
        }
    }

    for (var tp = 0; tp < targetPorts.length; tp++) {
        var fsp = targetPorts[tp].split('/');
        if (fsp.length !== 3) continue;
        var fn = fsp[0], sn = fsp[1], pn = fsp[2];
        var olist = null;
        if (mode === 'full') {
            // In full discovery mode, use LST-ONT first to quickly identify if a port has any named ALIAS/NAME
            var lr = queryChecked('LST-ONT::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn, 'L' + d + '_' + tp + '_' + (_seq++));
            var llist = lr ? lr.get('list') : null;
            if (!llist || llist.size() === 0) continue;
            var portHasNamed = false;
            for (var m = 0; m < llist.size(); m++) {
                var rowM = llist.get(m);
                var alM = escJson(rowM.get('ALIAS'));
                var nmM = escJson(rowM.get('NAME'));
                if ((alM !== '' && alM !== '--' && alM !== 'null') ||
                    (nmM !== '' && nmM !== '--' && nmM !== 'null' && nmM.indexOf('/Frame') < 0)) {
                    portHasNamed = true;
                    break;
                }
            }
            if (!portHasNamed) continue;
        }
        var or = queryChecked('LST-ONTRUNINFO::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn, 'R' + d + '_' + tp + '_' + (_seq++));
        if (!or) continue;
        olist = or.get('list');
        if (!olist || olist.size() === 0) continue;

        for (var k = 0; k < olist.size(); k++) {
            var ont = olist.get(k);
            // Strictly verify the returned ONT row actually belongs to this requested FN/SN/PN
            var rfn = escJson(ont.get('FN'));
            var rsn = escJson(ont.get('SN'));
            var rpn = escJson(ont.get('PN'));
            if ((rfn !== '' && rfn !== fn) || (rsn !== '' && rsn !== sn) || (rpn !== '' && rpn !== pn)) {
                continue;
            }
            var alias = escJson(ont.get('ALIAS'));
            var name = escJson(ont.get('NAME'));
            var ontid = escJson(ont.get('ONTID'));
            var runstat = escJson(ont.get('RUNSTAT'));
            var adminstat = escJson(ont.get('ADMINSTAT'));
            var lstup = escJson(ont.get('LSTUPTIME'));
            var lstdown = escJson(ont.get('LSTDOWNTIME'));
            var cause = '';

            var hasAlias = (alias !== '' && alias !== '--' && alias !== 'null');
            var hasCustomName = (name !== '' && name !== '--' && name !== 'null' && name.indexOf('/Frame') < 0);
            if (!hasAlias && !hasCustomName) continue;

            // CRITICAL FIX for Huawei U2000 V200R017 TL1 Bug:
            // Port-level LST-ONTRUNINFO copies row 0's LSTDOWNCAUSE onto every ONT on that PON port!
            // Querying with explicit ONTID=<id> (with strict ctag + FN/SN/PN/ONTID verification) returns the exact per-ONT cause.
            if (runstat.toLowerCase() !== 'up' && ontid !== '') {
                var sr = queryChecked('LST-ONTRUNINFO::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn + ',ONTID=' + ontid, 'S' + d + '_' + tp + '_' + k + '_' + (_seq++));
                var slist = sr ? sr.get('list') : null;
                var matchedSingle = false;
                if (slist && slist.size() > 0) {
                    var sont = slist.get(0);
                    var sfn = escJson(sont.get('FN'));
                    var ssn = escJson(sont.get('SN'));
                    var spn = escJson(sont.get('PN'));
                    var sid = escJson(sont.get('ONTID'));
                    if ((sfn === '' || sfn === fn) && (ssn === '' || ssn === sn) && (spn === '' || spn === pn) && (sid === '' || sid === ontid)) {
                        runstat = escJson(sont.get('RUNSTAT')) || runstat;
                        lstup = escJson(sont.get('LSTUPTIME')) || lstup;
                        lstdown = escJson(sont.get('LSTDOWNTIME')) || lstdown;
                        cause = escJson(sont.get('LSTDOWNCAUSE'));
                        matchedSingle = true;
                    }
                }
                if (!matchedSingle) {
                    cause = escJson(ont.get('LSTDOWNCAUSE'));
                }
            }

            System.out.println(
                '{"type":"ont","dev":"' + escJson(dev) + '","fn":"' + escJson(fn) + '","sn":"' + escJson(sn) +
                '","pn":"' + escJson(pn) + '","ontid":"' + ontid + '","alias":"' + alias + '","name":"' + name +
                '","runstat":"' + runstat + '","adminstat":"' + adminstat + '","lstup":"' + lstup +
                '","lstdown":"' + lstdown + '","cause":"' + cause + '"}'
            );
        }
    }
}
System.out.println('{"type":"done"}');
client.close();
