# Copyright (c) 2017 StackHPC Ltd.

import ipaddress
import re

# NOTE: jinja2 3.1.0 dropped contextfilter in favour of pass_context.
try:
    from jinja2 import pass_context
except ImportError:
    from jinja2 import contextfilter as pass_context


def _fail(reason):
    return {
        "diff": True,
        "reason": reason,
    }


def _pass():
    return {"diff": False}


def _netmask(netmask):
    """Return an IPv4 netmask, given as dotted quad or prefix length, as a
    dotted quad, the form used by Ansible facts."""
    return str(ipaddress.IPv4Network("0.0.0.0/%s" % netmask).netmask)


def extra_addresses_errors(interface):
    """Return a list of problems with an interface's extra_addresses.

    Extra addresses are only supported on a static interface with a primary
    IPv4 address and netmask, and not on a subinterface (e.g. eth0:1).

    :param interface: An item in interfaces_{ether,bridge,bond}_interfaces.
    :returns: A list of error strings, empty if extra_addresses is valid.
    """
    device = interface.get("device")
    extras = interface.get("extra_addresses")
    if extras is None:
        if "extra_addresses" in interface:
            return ["%s: extra_addresses must be a list" % device]
        return []
    if not extras:
        return []
    if not isinstance(extras, list):
        return ["%s: extra_addresses must be a list" % device]

    errors = []
    if interface.get("bootproto") != "static":
        errors.append("%s: extra_addresses requires bootproto: static" % device)
    if not interface.get("address") or not interface.get("netmask"):
        errors.append("%s: extra_addresses requires address and netmask"
                      % device)
    elif interface["address"] == "0.0.0.0":
        errors.append("%s: extra_addresses cannot be used with address "
                      "0.0.0.0" % device)
    if ":" in str(device):
        errors.append("%s: extra_addresses is not supported on "
                      "subinterfaces" % device)

    seen = {interface.get("address")}
    for extra in extras:
        if (not isinstance(extra, dict) or "address" not in extra or
                "netmask" not in extra):
            errors.append("%s: each extra_addresses entry needs address and "
                          "netmask: %s" % (device, extra))
            continue
        try:
            if not isinstance(extra["address"], str):
                raise ValueError("address must be a string")
            iface = ipaddress.IPv4Interface(
                "%s/%s" % (extra["address"], _netmask(extra["netmask"])))
        except ValueError:
            errors.append("%s: invalid IPv4 address or netmask in "
                          "extra_addresses: %s/%s"
                          % (device, extra["address"], extra["netmask"]))
            continue
        # The templates render addresses with ipaddr('host/prefix'), which
        # gives False for a network or broadcast address below /31.
        if (iface.network.prefixlen < 31 and
                iface.ip in (iface.network.network_address,
                             iface.network.broadcast_address)):
            errors.append("%s: extra_addresses entry is a network or "
                          "broadcast address: %s/%s"
                          % (device, extra["address"], extra["netmask"]))
            continue
        if extra["address"] in seen:
            errors.append("%s: duplicate address in extra_addresses: %s"
                          % (device, extra["address"]))
        seen.add(extra["address"])
    return errors


def _device(interface):
    """Return the device associated with an interface."""
    return interface["device"]


def _fact_name(device):
    """Return the name of the Ansible fact associated with an interface."""
    # Ansible fact names replace dashes and colons with an underscore.
    return re.sub(r"[\-\:]", "_", device)


def _fact(context, device):
    """Return the fact associated with an interface."""
    fact_name = _fact_name(device)
    return context["ansible_facts"][fact_name]


def _interface_check(context, interface, interface_type=None):
    """Check whether the active state of an Ethernet interface is as requested.

    :param context: Jinja2 context.
    :param interface: An item in interfaces_ether_interfaces.
    :param interface_type: The expected interface type.
    :returns: A dict containing 'diff' and 'reason' items.
    """
    device = _device(interface)

    # Existence
    fact_name = _fact_name(device)
    if fact_name not in context["ansible_facts"]:
        return _fail("Interface %s does not exist" % device)

    fact = _fact(context, device)

    # Interfaces with a colon (:) in their name are subinterfaces - effectively
    # secondary IP addresses on another interface.
    if ':' not in device:
        # State
        if not fact.get("active") and not bool(interface.get("ignore_status_check")):
            return _fail("Interface %s is not active" % device)

        # Type
        if interface_type:
            fact_type = fact["type"]
            if interface_type != fact_type:
                return _fail("Interface %s is of an unexpected type" % device)

    # Static IPv4 address
    if interface.get("bootproto") == "static" and interface.get("address"):
        fact_address = fact.get("ipv4", {}).get("address")
        secondaries = fact.get("ipv4_secondaries", None)

        if interface.get("extra_addresses"):
            # The kernel may list any of the addresses as the primary one, so
            # look for each extra address among all addresses on the device.
            present = {}
            for address_dict in [fact.get("ipv4", {})] + (secondaries or []):
                if address_dict.get("address"):
                    present[address_dict["address"]] = address_dict.get("netmask")
            for extra in interface["extra_addresses"]:
                if extra["address"] not in present:
                    return _fail("Interface %s is missing IPv4 address %s" %
                                 (device, extra["address"]))
                try:
                    netmask = _netmask(extra["netmask"])
                except (KeyError, ValueError):
                    return _fail("Interface %s has a missing or invalid "
                                 "netmask for IPv4 address %s" %
                                 (device, extra["address"]))
                if present[extra["address"]] != netmask:
                    return _fail("Interface %s has incorrect IPv4 netmask for "
                                 "address %s" % (device, extra["address"]))

        if interface["address"] != "0.0.0.0":
            # IP address
            if not fact_address:
                if not secondaries:
                    return _fail("Interface %s has no IPv4 address" % device)

            if secondaries:
                for address_dict in secondaries:
                    if interface['address'] == address_dict['address']:
                        fact['ipv4'] = address_dict
                        fact_address = address_dict['address']

            if fact_address != interface["address"]:
                return _fail("Interface %s has incorrect IPv4 address" % device)

            # Netmask
            if (interface.get("netmask") and
                    fact["ipv4"]["netmask"] != interface["netmask"]):
                return _fail("Interface %s has incorrect IPv4 netmask" % device)

            # Gateway
            if interface.get("gateway"):
                fact_gateway = context["ansible_facts"].get(
                    "default_ipv4", {}).get("gateway")
                if not fact_gateway:
                    return _fail("Default IPv4 gateway is missing")
                if interface["gateway"] != fact_gateway:
                    return _fail("Default IPv4 gateway is incorrect")

        elif fact_address and fact_address not in interface.get('allowed_addresses', []):
            return _fail("Interface %s has an IPv4 address but none was "
                         "requested" % device)

    # Static IPv6 address
    if interface.get("bootproto") == "static" and interface.get("ip6"):
        fact_address = fact.get("ipv6", [])
        # IP address
        if len(fact_address) == 0:
            return _fail("Interface %s has no IPv6 address" % device)

        for item in fact_address:
            if item["address"] == interface["ip6"]["address"] and item["prefix"] == str(interface["ip6"]["prefix"]):
                break
        else:
            return _fail("Interface %s has incorrect IPv6 address" % device)

        # Gateway
        if interface["ip6"].get("gateway"):
            fact_gateway = context["ansible_facts"].get(
                "default_ipv6", {}).get("gateway")
            if not fact_gateway:
                return _fail("Default IPv6 gateway is missing")
            if interface["ip6"]["gateway"] != fact_gateway:
                return _fail("Default IPv6 gateway is incorrect")

    # MTU
    if interface.get("mtu"):
        fact_mtu = fact.get("mtu")
        if interface["mtu"] != fact_mtu:
            return _fail("Interface %s has incorrect MTU" % device)

    return _pass()


@pass_context
def ether_check(context, interface):
    """Check whether the active state of an Ethernet interface is as requested.

    :param context: Jinja2 context.
    :param interface: An item in interfaces_ether_interfaces.
    :returns: A dict containing 'diff' and 'reason' items.
    """
    if interface.get('type') in ('ipoib', 'infiniband'):
        result = _interface_check(context, interface, "infiniband")
    elif interface.get('type') == 'loopback':
        result = _interface_check(context, interface, "loopback")
    else:
        result = _interface_check(context, interface, "ether")
    return result


@pass_context
def bridge_check(context, interface):
    """Check whether the active state of a bridge interface is as requested.

    :param context: Jinja2 context.
    :param interface: An item in interfaces_ether_interfaces.
    :returns: A dict containing 'diff' and 'reason' items.
    """
    result = _interface_check(context, interface, "bridge")
    if result["diff"]:
        return result

    device = _device(interface)
    fact = _fact(context, device)

    # Bridge ports
    fact_ports = fact.get("interfaces", [])
    interface_ports = interface.get("ports", [])
    missing = set(interface_ports) - set(fact_ports)
    if missing:
        return _fail("Bridge interface %s has missing ports: %s" %
                     (device, ", ".join(missing)))

    for port in interface_ports:
        port_interface = {"device": port}
        result = _interface_check(context, port_interface)
        if result["diff"]:
            return result

    return result


@pass_context
def bond_check(context, interface):
    """Check whether the active state of a bond interface is as requested.

    :param context: Jinja2 context.
    :param interface: An item in interfaces_ether_interfaces.
    :returns: A dict containing 'diff' and 'reason' items.
    """
    result = _interface_check(context, interface, "bonding")
    if result["diff"]:
        return result

    device = _device(interface)
    fact = _fact(context, device)

    # Bond mode
    if interface.get("bond_mode"):
        fact_mode = fact["mode"]
        # Convert numerical modes to the named modes presented by ansible.
        mode_lookup = {
            "1": "active-backup",
            "2": "balance-xor",
            "3": "broadcast",
            "4": "802.3ad",
            "5": "balance-tlb",
            "6": "balance-alb",
        }
        interface_mode = str(interface["bond_mode"])
        interface_mode = mode_lookup.get(interface_mode, interface_mode)
        if interface_mode != fact["mode"]:
            return _fail("Bond interface %s has incorrect bond mode" % device)

    # Bond miimon
    if interface.get("bond_miimon"):
        fact_miimon = fact["miimon"]
        if str(interface["bond_miimon"]) != fact["miimon"]:
            return _fail("Bond interface %s has incorrect miimon" % device)

    # Bond slaves
    fact_slaves = fact.get("slaves", [])
    interface_slaves = interface.get("bond_slaves", [])
    missing = set(interface_slaves) - set(fact_slaves)
    if missing:
        return _fail("Bond interface %s has missing slaves: %s" %
                     (device, ", ".join(missing)))
    additional = set(fact_slaves) - set(interface_slaves)
    if additional:
        return _fail("Bond interface %s has additional slaves: %s" %
                     (device, ", ".join(additional)))

    for slave in interface_slaves:
        slave_interface = {"device": slave}
        result = _interface_check(context, slave_interface)
        if result["diff"]:
            return result

    return result


class FilterModule(object):
    """Interface comparison filters."""

    def filters(self):
        return {
            'ether_check': ether_check,
            'bridge_check': bridge_check,
            'bond_check': bond_check,
            'extra_addresses_errors': extra_addresses_errors,
        }
