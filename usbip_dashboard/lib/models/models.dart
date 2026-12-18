class ServerComputer {
  final String id;
  final String name;
  final bool online;
  final String tunnelAddress;
  final String localIp;
  final String hostname;
  final String os;
  final int lastSeen;
  final String version;

  ServerComputer({
    required this.id,
    required this.name,
    required this.online,
    required this.tunnelAddress,
    required this.localIp,
    required this.hostname,
    required this.os,
    required this.lastSeen,
    required this.version,
  });

  factory ServerComputer.fromMap(String id, Map<dynamic, dynamic> map) {
    return ServerComputer(
      id: id,
      name: map['name']?.toString() ?? 'Unknown',
      online: map['online'] == true,
      tunnelAddress: map['tunnel_address']?.toString() ?? '',
      localIp: map['local_ip']?.toString() ?? '',
      hostname: map['hostname']?.toString() ?? '',
      os: map['os']?.toString() ?? '',
      lastSeen: (map['last_seen_ms'] as num?) != null
          ? ((map['last_seen_ms'] as num).toInt() ~/ 1000)
          : ((map['last_seen'] as num?)?.toInt() ?? 0),
      version: map['version']?.toString() ?? map['app_version']?.toString() ?? '',
    );
  }
}

class UsbDevice {
  final String id;
  final String name;
  final String busId;
  final String vidPid;
  final String status;
  final String command;
  final String commandStatus;
  final String allowedClientId;
  final String allowedClientName;

  UsbDevice({
    required this.id,
    required this.name,
    required this.busId,
    required this.vidPid,
    required this.status,
    required this.command,
    required this.commandStatus,
    this.allowedClientId = '',
    this.allowedClientName = '',
  });

  factory UsbDevice.fromMap(String id, Map<dynamic, dynamic> map) {
    return UsbDevice(
      id: id,
      name: map['name']?.toString() ?? 'USB Device',
      busId: map['display_bus_id']?.toString() ?? map['bus_id']?.toString() ?? '',
      vidPid: map['vid_pid']?.toString() ?? '',
      status: map['status']?.toString() ?? 'available',
      command: map['command']?.toString() ?? 'none',
      allowedClientId: map['allowed_client_id']?.toString() ?? '',
      allowedClientName: map['allowed_client_name']?.toString() ?? '',
      commandStatus: map['command_status']?.toString() ?? 'done',
    );
  }
}
