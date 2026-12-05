# YRM100 UHF RFID Lab for Raspberry Pi

A small, menu-driven Python laboratory tool for exploring passive UHF RFID tags with a YRM100/M100 reader module. It can inventory tags, read EPC/TID/User memory, write EPC/TID/User memory where supported, and copy an EPC from one tag to another with read-back verification.

This project is intended for a controlled lab and tags you own or are authorized to test. RFID behavior varies by tag IC and reader firmware; a successful software test does not guarantee every tag has the same memory or write capabilities.

## Table of contents

- [UHF RFID overview](#uhf-rfid-overview)
- [What this lab does](#what-this-lab-does)
- [Hardware and software](#hardware-and-software)
- [Raspberry Pi installation](#raspberry-pi-installation)
- [Interactive menu](#interactive-menu)
- [Command-line use](#command-line-use)
- [Memory banks and write behavior](#memory-banks-and-write-behavior)
- [Testing and verification](#testing-and-verification)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [References](#references)

## UHF RFID overview

UHF RFID (ultra-high-frequency radio-frequency identification) identifies objects using a radio reader and a small tag. This project targets passive UHF tags that follow the EPC Class 1 Generation 2 air-interface family, commonly associated with ISO/IEC 18000-63.

### How it works

1. The reader emits radio-frequency energy through its antenna.
2. A passive tag harvests some of that energy to power its chip; it typically has no battery.
3. The reader and tag exchange short radio commands. The tag can backscatter a response by changing how it reflects the reader's signal.
4. The reader module translates those radio operations into a serial protocol. This project sends commands to the YRM100/M100 over USB serial and parses the module's replies.

The software performs inventory (discovering/responding tags), memory reads, and memory writes. Read/write commands generally address a single selected tag. For reliable lab work, place one tag in the antenna field at a time.

### Advantages

- **No tag battery:** passive tags are inexpensive and can remain usable for years under normal conditions.
- **Fast identification:** readers can inventory tags without optical line of sight.
- **Useful read range:** range can be longer than low-frequency or HF/NFC systems, depending on the tag, antenna, reader power, environment, and legal region.
- **Bulk inventory potential:** suitable systems can identify many tagged objects in a short time.
- **Small form factors:** tags are available as labels, cards, inlays, hard tags, and embedded identifiers.

### Limitations and practical considerations

- **Radio environment matters:** metal, liquids, nearby readers, tag orientation, antenna polarization, and the distance from the antenna can reduce or vary read performance.
- **No guaranteed range:** performance depends on the complete system, not just the tag or reader specification.
- **Memory differs by tag:** EPC and TID are standard concepts, but User memory is optional and its capacity varies. Some tags have no accessible User bank.
- **Writes are conditional:** a bank can be read-only, locked, protected by an access password, absent, or unsupported by a specific tag IC. The standard does not mean every tag accepts every write.
- **TID is normally manufacturer/chip identification:** usually factory-programmed and not writable. Special programmable-TID tags exist; use their vendor documentation and a test tag.
- **Not an access-control system by itself:** an EPC is an identifier, not encryption or proof of authenticity. Sensitive applications need additional security mechanisms.
- **Regional rules apply:** UHF frequency bands and permitted reader settings differ by country. Select the region where the hardware is being operated and follow local regulations.

### Typical use cases

- Inventory and asset tracking in warehouses, labs, libraries, and retail.
- Supply-chain and logistics identification.
- Tool, equipment, and sample tracking.
- Testing tag memory layouts and reader integrations.
- Education and prototyping for RFID applications.

## What this lab does

The project is a practical Raspberry Pi test bench around a YRM100/M100 UHF reader module. The Python application:

- communicates with the reader over a USB serial port at **115200 baud, 8-N-1, no flow control**;
- configures the reader's RF region;
- inventories tags and reports EPC, PC, and CRC;
- reads EPC, TID, or User memory;
- writes EPC, TID, or User memory and attempts read-back verification;
- guides an EPC copy from a source tag to a destination tag, optionally copying readable User memory;
- includes protocol-level automated tests that run without reader hardware.

### Memory banks in brief

| Bank | Bank number | Purpose | Notes |
|---|---:|---|---|
| Reserved | 0 | Kill and access passwords | This app does not expose password or lock operations. |
| EPC | 1 | Electronic Product Code and Protocol Control word | EPC writes are supported and verified by reading inventory back. |
| TID | 2 | Tag/chip identifier | Commonly factory-programmed/read-only; writing only works on specially writable tags. |
| User | 3 | Optional application memory | Capacity and write support depend on the tag. |

## Hardware and software

### Hardware

- Raspberry Pi running a current Raspberry Pi OS or another supported Linux distribution.
- YRM100/M100 UHF RFID module and compatible antenna.
- Passive UHF tags appropriate for the module's supported region.
- USB cable/data connection from the reader module to the Pi.

The tested setup enumerated a QinHeng CH340/CH341 USB-serial bridge (`1a86:7523`), commonly as `/dev/ttyUSB0`. Other module revisions or USB bridges may appear differently.

### Software

- Python 3
- `python3-venv` and `python3-pip`
- `pyserial` (installed by the launcher from `requirements.txt`)

## Raspberry Pi installation

1. Clone the repository and enter the project directory:

   ```sh
   git clone https://github.com/<your-github-user>/yrm100-rfid.git
   cd yrm100-rfid
   ```

2. Install Python and virtual-environment support:

   ```sh
   sudo apt update
   sudo apt install -y python3 python3-venv python3-pip
   ```

3. Connect the reader and check that Linux sees its serial device:

   ```sh
   lsusb
   ls -l /dev/ttyUSB* /dev/ttyACM* 2>/dev/null
   dmesg | tail -n 30
   ```

   For a CH340/CH341 USB bridge, Linux commonly uses the `ch341` kernel driver. If no device appears, reconnect the reader and inspect `dmesg`; on some systems `sudo modprobe ch341` may help.

4. Give your normal user permission to access serial devices, then log out and back in:

   ```sh
   sudo usermod -aG dialout "$USER"
   ```

   Running as root may work for a quick test, but using a normal account with serial-group access is preferable.

5. Launch the interactive app:

   ```sh
   sh run.sh
   ```

   The launcher creates a project-local `.venv` and installs dependencies on first run. It refreshes dependencies if `requirements.txt` changes. The virtual environment and Python cache are excluded from Git.

To select a specific serial device:

```sh
sh run.sh --port /dev/ttyUSB0
```

To list serial ports:

```sh
sh run.sh ports
```

## Interactive menu

Start the application with `sh run.sh`. Select the RF region, then choose an operation:

### 1. Read a tag

Choose EPC, TID, or User memory. EPC is displayed from the inventory result. TID and User reads ask for a word count; one word is 16 bits (2 bytes). After a read, choose to read another tag, return to the main menu, or exit.

### 2. Continuously scan

Repeatedly inventories tags and prints each detected EPC, PC, CRC, and count. Press `Ctrl+C` to stop the scan and show the summary.

### 3. Write/change memory

Choose EPC, TID, or User, enter even-length hexadecimal bytes, present one tag, and confirm the write. EPC writes are sent one 16-bit word at a time because tag IC support for multiword/block writes varies. The implementation skips unchanged EPC words and re-identifies the tag as the EPC changes. Keep the tag on the antenna during the operation. The application continues inventorying after the write until it detects and verifies the requested EPC; `Ctrl+C` interrupts verification.

TID writes are available for experiments with specifically writable-TID tags. Most ordinary tags will not allow their TID to be changed. User writes require the tag to have the requested User memory and allow writing under its lock/password state.

### 4. Copy/clone

The guided workflow:

1. Inventories the source tag and records its EPC.
2. Attempts to discover and read accessible User memory. If these reads repeatedly time out, it can continue with EPC only.
3. Asks you to remove the source and present a destination tag with a compatible EPC length.
4. Shows the source and destination EPCs and asks for confirmation.
5. Writes selected data and verifies the destination EPC by inventory read-back.

If User memory could not be read, the copy is EPC-only. The process does not copy TID, reserved passwords, or lock settings. For consistent results, present one tag at a time and follow the prompts to remove the source before presenting the destination.

## Command-line use

The same commands can be run directly through the launcher, which uses the project virtual environment:

```sh
sh run.sh ports
sh run.sh --port /dev/ttyUSB0 scan --region us
sh run.sh --port /dev/ttyUSB0 scan --region us --continuous
sh run.sh --port /dev/ttyUSB0 set-region us
sh run.sh --port /dev/ttyUSB0 read --region us --bank epc
sh run.sh --port /dev/ttyUSB0 read --region us --bank tid --words 4
sh run.sh --port /dev/ttyUSB0 read --region us --bank user --words 8
sh run.sh --port /dev/ttyUSB0 write --region us --bank user --data 48656C6C6F202020
sh run.sh --port /dev/ttyUSB0 write --region us --bank epc --data E200470578806820107C0111
sh run.sh --port /dev/ttyUSB0 write --region us --bank tid --data E2003412
sh run.sh --port /dev/ttyUSB0 copy --region us
```

The RF region can be `china2`, `china1`, `us`, `europe`, or `korea`. If omitted, the app prompts and defaults to US when Enter is pressed. Choose the correct region for the device's actual location; do not rely on the default if it is not appropriate.

To provide a nonzero access password, add it as eight hexadecimal digits:

```sh
sh run.sh --port /dev/ttyUSB0 --password 1234ABCD read --region us --bank user --words 4
```

Write data is hexadecimal, must contain complete bytes, and must be word-aligned (an even number of bytes). EPC data is limited to 62 bytes. The CLI asks for confirmation before writing.

## Memory banks and write behavior

UHF Gen2 describes memory banks and operations, but the tag IC determines actual capacity and capabilities. In particular:

- The EPC bank contains a CRC word, a PC word, and the EPC words. The tag calculates the CRC. EPC writes therefore do not write the CRC word.
- The application selects an EPC tag using the EPC memory bank, a bit pointer after the CRC and PC, and the reader's current Query session/target. It allows the selection filter to settle and explicitly enables it before memory operations.
- EPC words are written separately. The application skips words that already match, re-inventories the changing EPC as needed, and only reports success once the requested EPC appears in inventory.
- The User bank is optional. An out-of-range response (for example, module error `0xA3`) means the requested range is not accessible; it does not by itself prove the bank is locked.
- TID is generally chip identification and usually read-only. Only test writable TID on a tag whose manufacturer explicitly documents it.
- An unsuccessful write can result from a lock, access password, unsupported bank/range, tag movement, RF conditions, or tag-specific limitations. A module error must be interpreted with the selected bank and tag documentation.

## Testing and verification

Run the automated protocol and CLI tests without connecting a reader:

```sh
python3 -m unittest -v
```

The tests cover frame construction and parsing, EPC/TID/User addressing, writes, response handling, retries, and simulated menu/CLI flows. They are useful after changes but do not replace testing with a physical reader and tag.

The EPC write and copy workflows have been tested successfully with physical tags on the Raspberry Pi lab setup. On that setup, EPC read-back confirmed the changed value. User-memory access timed out on the test tags, so the copy was verified in EPC-only mode. Writable TID has not yet been validated on hardware; it requires the specially writable-TID test tag.

## Troubleshooting

### No serial port found

- Check the USB connection and run `lsusb` and `dmesg`.
- Check `/dev/ttyUSB*` and `/dev/ttyACM*`.
- For a CH340/CH341 USB bridge, check that the `ch341` driver is available.
- If using a normal user, confirm membership in `dialout` and start a new login session.
- Close serial monitors or other programs that may already own the port.

### Inventory says no tag

The reader's blue LED indicates RF activity, not necessarily a successfully decoded EPC. Reposition or rotate the tag, keep one tag in the field, check the RF region, and verify the serial device. The application retries or prompts on documented no-tag responses.

### EPC write verification

EPC writes and read-back verification have been successfully tested with physical tags on the Raspberry Pi lab setup. During a write, keep the tag flat, still, and on the antenna while the program writes changed words and scans for intermediate/final EPC values. Temporary “no tag” responses can occur; the program retries inventory automatically and does not report success until it reads the requested EPC back. If the program is interrupted or exits without the `EPC read-back verified` message, use the read or continuous-scan option to check the tag before attempting another write.

### User memory read times out or returns `0xA3`

The tag may have no accessible User bank, the requested range may exceed its capacity, the tag may have moved, or the RF link may be weak. The EPC copy can continue without User memory. Check the exact tag IC data sheet for its User-bank size and access conditions.

### Write is rejected

Check that the tag supports the selected bank/range, is present and well positioned, and does not require a different access password. For TID, confirm that the tag is specifically designed for writable TID.

## Limitations

- Designed for the YRM100/M100 serial command protocol; other readers may not be compatible.
- RFID hardware and tag IC behavior vary by model and firmware.
- Inventory operations work best with one tag at a time; multi-tag selection/collision workflows are not the focus of this lab.
- User-memory discovery is limited to the application's configured maximum and what the module/tag reports as readable.
- The application does not implement Kill, Lock, password-management, or bulk inventory-management workflows.
- No physical hardware test can be run by the automated test suite.

## References

### RFID standards and data encoding

- [GS1 EPC UHF Gen2 air-interface protocol](https://www.gs1.org/standards/rfid/uhf-air-interface-protocol) — overview and access point for the Gen2 air-interface specification.
- [GS1 EPC Tag Data Standard (TDS)](https://www.gs1.org/standards/tds) — EPC encoding schemes and tag data representation.
- [ISO standards catalogue](https://www.iso.org/standards.html) — use the catalogue to look up ISO/IEC 18000-63 and its current edition. The full standard may require purchase or institutional access.

### Reader module and protocol

- [M5Stack Unit UHF-RFID product documentation](https://docs.m5stack.com/en/unit/uhf_rfid) — JRD-4035-based module specifications, operating bands, serial interface and linked resources.
- [M5Stack Unit UHF-RFID common control protocol (PDF)](https://m5stack-doc.oss-cn-shenzhen.aliyuncs.com/842/Unit-RFID-UHF-Protocol-EN.pdf) — serial command and response protocol for the reader module.
- [M5Stack M5Unit-RFID source repository](https://github.com/m5stack/M5Unit-RFID) — official library implementation; useful as a code-level reference, but not a replacement for the protocol specification.
- [M5Stack UHF Gen2 semantics layer](https://github.com/m5stack/M5Unit-RFID/blob/main/src/uhf/uhf_layer.cpp) — implementation reference for Gen2 memory selection and word-addressing behavior.

### Memory-bank background

- [UHF RFID EPC, TID, and User Memory: Functions and Read/Write Rules — RFID-Pro](https://rfid-pro.com/uhf-rfid-epc-tid-and-user-memory-functions-and-read-write-rules/) — accessible secondary overview of the memory banks and common write/protection behavior. Tag-specific datasheets and the Gen2 standard take precedence where capabilities differ.
- [NXP UCODE 9xm datasheet](https://www.nxp.com/docs/en/data-sheet/SL3S1005.pdf) — an example of a tag IC with configurable EPC/User-memory capabilities.
- [Impinj M700 Series endpoint ICs](https://www.impinj.com/products/endpoint-ics/impinj-m700-series) — an example product family with multiple tag memory configurations.

The protocol PDF and M5Stack implementation were used as reader-specific references while developing this lab. The RFID-Pro article is secondary background, not the normative standard. EPC/TID/User capabilities still vary by tag IC; consult the exact tag datasheet for memory size, passwords, lock behavior, and whether TID is writable. For command details and regional settings, use the reader module manual and the applicable local radio rules.
