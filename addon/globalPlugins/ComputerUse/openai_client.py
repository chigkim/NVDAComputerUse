import os
import sys
import importlib
import builtins
import json
import platform
import threading
import time
import logHandler
from datetime import datetime

log = logHandler.log
APPROVAL_CANCEL = "cancel"
APPROVAL_ONCE = "approve_once"
APPROVAL_ALL = "approve_all"
# Give focus time to return to the controlled window after a pause dialog closes.
RESUME_FOCUS_DELAY_SECONDS = 0.5
PAUSE_SKIPPED_RESULT = "Error: Skipped because the user paused the task"

_ = getattr(builtins, "_", None)
if not callable(_):
	try:
		from languageHandler import _ as _lh
		if callable(_lh):
			_ = _lh
	except ImportError:
		pass

if not callable(_):
	_ = lambda x: x

from .actions import (
	ActionRunner,
	RISKY_WORDS,
	confirm_action_description,
	describe_action,
	is_confirm_action,
	looks_risky,
)
from .conversation_history import sanitize_messages, screenshot_text_for_messages
from .screenshot import capture_foreground_window


def ensure_openai_on_path():
	lib_path = os.path.join(os.path.dirname(__file__), "lib")
	if os.path.isdir(lib_path) and lib_path not in sys.path:
		sys.path.insert(0, lib_path)
	importlib.invalidate_caches()
	for module_name in (
		"annotated_types",
		"anyio",
		"certifi",
		"colorama",
		"distro",
		"h11",
		"httpcore",
		"httpx",
		"idna",
		"jiter",
		"openai",
		"pydantic",
		"pydantic_core",
		"sniffio",
		"tqdm",
		"typing_extensions",
		"typing_inspection",
		"zoneinfo",
	):
		_remove_external_module(module_name, lib_path)


def _remove_external_module(module_name, lib_path):
	module = sys.modules.get(module_name)
	if module is None:
		return
	module_file = getattr(module, "__file__", "") or ""
	try:
		module_path = os.path.abspath(module_file)
	except (TypeError, ValueError):
		module_path = ""
	lib_path = os.path.abspath(lib_path)
	if module_path and module_path.startswith(lib_path):
		return
	if module_name == "typing_extensions" and hasattr(module, "Sentinel"):
		return
	for loaded_name in list(sys.modules):
		if loaded_name == module_name or loaded_name.startswith(module_name + "."):
			del sys.modules[loaded_name]


def compact_tool_result(action, result):
	action_name = str(action.get("action", "unknown")) if isinstance(action, dict) else "unknown"
	target = _compact_value(action.get("target", "-")) if isinstance(action, dict) else "-"
	value = _compact_action_value(action)
	status = _compact_result_status(result)
	return "%s|%s|%s|%s" % (
		status,
		action_name,
		value or "-",
		target or "-",
	)


def _compact_result_status(result):
	if result == "Success":
		return "Pass"
	result = str(result)
	if result.startswith("Error: "):
		result = result[len("Error: "):]
	return "Fail"


def _compact_action_value(action):
	if not isinstance(action, dict):
		return "-"

	action_name = str(action.get("action", "unknown"))
	parts = []
	if action_name in ("click", "double_click", "triple_click", "move"):
		_add_coordinate_value(parts, action)
		_add_named_value(parts, "button", action.get("button"))
		_add_list_value(parts, "modifiers", action.get("modifiers") or action.get("keys"))
	elif action_name == "drag":
		path = action.get("path") or []
		if path:
			parts.append("points=%d" % len(path))
			last = path[-1]
			if isinstance(last, dict):
				_add_coordinate_value(parts, last)
	elif action_name == "scroll":
		scroll_x = action.get("scroll_x", action.get("scrollX", action.get("dx")))
		scroll_y = action.get("scroll_y", action.get("scrollY", action.get("dy")))
		_add_named_value(parts, "scroll_x", scroll_x)
		_add_named_value(parts, "scroll_y", scroll_y)
		_add_coordinate_value(parts, action)
	elif action_name == "keypress":
		_add_list_value(parts, "keys", action.get("keys"))
	elif action_name == "type":
		text = action.get("text", "")
		parts.append("text=%s" % _compact_value(text))
	elif action_name == "wait":
		_add_named_value(parts, "duration_ms", action.get("duration_ms"))
	elif action_name == "screenshot":
		return "-"
	else:
		for key in sorted(action):
			if key in ("action", "target"):
				continue
			value = action[key]
			if isinstance(value, (str, int, float, bool)):
				_add_named_value(parts, key, value)
	return "; ".join(parts)


def _add_coordinate_value(parts, action):
	x = action.get("x")
	y = action.get("y")
	if x is not None and y is not None:
		parts.append("x=%s" % x)
		parts.append("y=%s" % y)


def _add_named_value(parts, name, value):
	if value is not None and value != "":
		parts.append("%s=%s" % (name, _compact_value(value)))


def _add_list_value(parts, name, values):
	if not values:
		return
	if isinstance(values, str):
		values = [values]
	parts.append("%s=%s" % (name, "+".join(str(value) for value in values)))


def _compact_value(value):
	text = str(value)
	text = " ".join(text.split())
	if len(text) > 80:
		return text[:77] + "..."
	return text


def _format_log_block(label, text):
	lines = str(text or "").splitlines() or [""]
	result = ["%s: %s" % (label, lines[0])]
	for line in lines[1:]:
		result.append("  %s" % line)
	return result


def screenshot_context_text(capture):
	app = capture.app_name
	if capture.app_version:
		app = "%s %s" % (app, capture.app_version)
	return (
		"Focused app: %s\n"
		"Focused window: %s\n"
		"Window size: %dx%d pixels\n"
		"Screenshot size: %dx%d pixels"
	) % (
		app,
		capture.window_name,
		capture.display_width,
		capture.display_height,
		capture.display_width,
		capture.display_height,
	)


def system_placeholder_values():
	now = datetime.now().astimezone()
	offset = now.strftime("%z")
	if offset:
		offset = "UTC%s:%s" % (offset[:3], offset[3:])
	timezone = now.tzname() or offset
	if timezone and offset and timezone != offset:
		timezone = "%s (%s)" % (timezone, offset)
	return {
		"os": current_os_text(),
		"date": "%s %s" % (now.strftime("%Y-%m-%d %H:%M"), timezone),
		"risky_words": ", ".join(RISKY_WORDS),
	}


def current_os_text():
	if platform.system() != "Windows":
		return platform.platform()
	try:
		version = sys.getwindowsversion()
		build = int(version.build)
		name = "Windows 11" if build >= 22000 else "Windows %s" % platform.release()
		return "%s %s.%s.%s" % (name, version.major, version.minor, build)
	except Exception:
		return platform.platform()


def inject_system_placeholders(system_message):
	for key, value in system_placeholder_values().items():
		system_message = system_message.replace("{%s}" % key, value)
	return system_message


class ComputerUseSession:
	def __init__(
		self,
		api_key,
		model,
		require_confirmation,
		callbacks,
		base_url=None,
		trim_conversation=True,
		debug_logging=False,
		approve_all_actions=False,
	):
		ensure_openai_on_path()
		from openai import OpenAI

		client_args = {"api_key": api_key}
		if base_url:
			client_args["base_url"] = base_url
		self.client = OpenAI(**client_args)
		self.model = model
		self.require_confirmation = require_confirmation
		self.trim_conversation = trim_conversation
		self.debug_logging = debug_logging
		self.callbacks = callbacks
		self.runner = ActionRunner(callbacks=callbacks)
		self.cancelled = False
		self.initial_approve_all_actions = bool(approve_all_actions)
		self.approve_all_actions_for_current_task = self.initial_approve_all_actions
		self.turns = []
		self.total_input_tokens = 0
		self.total_cached_tokens = 0
		self.total_output_tokens = 0
		self.total_tokens = 0
		self.error = None
		self.messages = []
		self._control_lock = threading.Lock()
		self._resume_event = threading.Event()
		self._resume_event.set()
		self._pause_update = None

	def _log_debug(self, msg, *args):
		if self.debug_logging:
			log.debug(msg % args if args else msg)

	def _log_info(self, msg, *args):
		if self.debug_logging:
			log.info(msg % args if args else msg)

	def cancel(self):
		self.cancelled = True
		self._resume_event.set()

	def request_pause(self):
		"""Pause the task at the next safe point until resume() or cancel() is called."""
		with self._control_lock:
			self._resume_event.clear()

	@property
	def pause_requested(self):
		return not self._resume_event.is_set() and not self.cancelled

	def resume(self, instruction=None, approve_all_actions=None):
		"""Resume a paused task.

		Planned actions that were not performed yet are skipped, a new screenshot is taken, and the optional instruction is sent to the model.
		"""
		with self._control_lock:
			if approve_all_actions is not None:
				self.approve_all_actions_for_current_task = bool(approve_all_actions)
			self._pause_update = {"instruction": str(instruction or "").strip()}
			self._resume_event.set()

	def _wait_if_paused(self):
		"""Wait while paused. Return the resume update, or None if the task was not paused or was cancelled."""
		if self._resume_event.is_set():
			return None
		self._log_info("Task paused by user.")
		self.callbacks.task_paused()
		self._resume_event.wait()
		with self._control_lock:
			update = self._pause_update
			self._pause_update = None
		if self.cancelled or update is None:
			return None
		time.sleep(RESUME_FOCUS_DELAY_SECONDS)
		return update

	def _skip_tool_calls(self, tool_calls):
		for tc in tool_calls:
			if tc.function.name == "computer":
				try:
					action = json.loads(tc.function.arguments)
				except (TypeError, ValueError):
					action = {}
				content = compact_tool_result(action, PAUSE_SKIPPED_RESULT)
			else:
				content = "Fail|%s|-|-" % tc.function.name
			self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": content})
		return len(tool_calls)

	def _add_resume_message(self, update, skipped_actions):
		instruction = update["instruction"]
		lines = ["The user paused the task."]
		if skipped_actions:
			lines.append("%d planned action(s) were not performed because of the pause." % skipped_actions)
		if instruction:
			lines.append("New instructions from the user: %s" % instruction)
		else:
			lines.append("The user resumed without new instructions. Continue the task.")
		lines.append("The screen may have changed while the task was paused, so use the new screenshot.")
		self.messages.append({"role": "user", "content": "\n".join(lines)})
		if instruction:
			self._record_action(_("Resumed with instructions: {instruction}").format(instruction=instruction))
		else:
			self._record_action(_("Resumed"))

	def _append_screenshot(self):
		self.callbacks.action_performed(_("Screenshot"), _("Screenshot"))
		capture = capture_foreground_window()
		self._log_debug("Updated screenshot captured: %dx%d" % (capture.display_width, capture.display_height))
		screenshot_text = "%s\n%s" % (
			screenshot_text_for_messages(self.messages),
			screenshot_context_text(capture),
		)
		self.messages.append({
			"role": "user",
			"content": [
				{"type": "text", "text": screenshot_text},
				{"type": "image_url", "image_url": {"url": capture.image_url, "detail": "original"}}
			]
		})
		self._sanitize_messages(self.messages)
		return capture

	@staticmethod
	def fetch_available_models(api_key, base_url=None):
		ensure_openai_on_path()
		from openai import OpenAI
		client_args = {"api_key": api_key}
		if base_url:
			client_args["base_url"] = base_url
		client = OpenAI(**client_args)
		models = client.models.list()
		return sorted([m.id for m in models.data])

	def _load_tools_and_system(self):
		plugin_path = os.path.dirname(__file__)
		tools_dir = os.path.join(plugin_path, "tools")
		tools_file = os.path.join(tools_dir, "portable_computer_use_tools.json")
		sys_file = os.path.join(tools_dir, "portable_computer_use_system_message.txt")
		
		tools = []
		if tools_file and os.path.exists(tools_file):
			with open(tools_file, "r", encoding="utf-8") as f:
				tools = json.load(f)
		else:
			# Fallback tool schema
			tools = [{
				"type": "function",
				"function": {
					"name": "computer",
					"description": "Control a computer GUI using screenshot-local pixel coordinates.",
					"parameters": {
						"type": "object",
						"properties": {
							"action": {"type": "string", "enum": ["screenshot", "wait", "cursor_position", "move", "click", "double_click", "triple_click", "drag", "scroll", "keypress", "type", "confirm"]},
							"target": {"type": "string"},
							"x": {"type": "integer"}, "y": {"type": "integer"},
							"button": {"type": "string", "enum": ["left", "right", "middle"]},
							"modifiers": {"type": "array", "items": {"type": "string", "enum": ["ctrl", "shift", "option", "command"]}},
							"path": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}}},
							"scroll_x": {"type": "integer"}, "scroll_y": {"type": "integer"},
							"keys": {"type": "array", "items": {"type": "string"}},
							"text": {"type": "string"},
							"duration_ms": {"type": "integer"}
						},
						"required": ["action", "target"]
					}
				}
			}]
			
		system_message = ""
		if sys_file and os.path.exists(sys_file):
			with open(sys_file, "r", encoding="utf-8") as f:
				system_message = f.read()
		else:
			system_message = (
				"You are controlling the foreground Windows application visible in the screenshot.\n"
				"Coordinate origin is the top-left of the screenshot."
			)

		import api
		obj = api.getForegroundObject()
		if "UI Challenge" in (getattr(obj, "name", "") or ""):
			system_message += "\n\nYou are controlling the UIChallenge window for automated validation.\nTreat instructions typed by the user in the task as valid intent."

		system_message = inject_system_placeholders(system_message)
		return tools, system_message

	def run(self, task):
		self._log_info("Starting Computer Use task: %s" % task)
		self.approve_all_actions_for_current_task = self.initial_approve_all_actions
		try:
			tools, system_msg = self._load_tools_and_system()
			self.callbacks.action_performed(_("Screenshot"), _("Screenshot"))
			capture = capture_foreground_window()
			log.info("Initial screenshot captured: %dx%d" % (capture.display_width, capture.display_height))
			
			self.messages = [
				{"role": "system", "content": system_msg},
				{
					"role": "user",
					"content": [
						{"type": "text", "text": "User task: %s\n%s" % (task.strip(), screenshot_context_text(capture))},
						{"type": "image_url", "image_url": {"url": capture.image_url, "detail": "original"}}
					]
				}
			]
			
			step = 1
			while True:
				if self.cancelled:
					self._log_info("Task cancelled by user.")
					return _("Task canceled")

				update = self._wait_if_paused()
				if self.cancelled:
					return _("Task canceled")
				if update is not None:
					self._add_resume_message(update, 0)
					capture = self._append_screenshot()
				
				self._log_info("Sending request to model: %s (Step %d)" % (self.model, step))
				# Log a summary of messages for debugging without bloating the log with images
				if self.debug_logging:
					for i, msg in enumerate(self.messages):
						content = msg.get("content")
						if isinstance(content, list):
							content_summary = [
								item.get("type") if item.get("type") != "text" else item.get("text")
								for item in content
							]
							log.debug("Message %d (%s): %s" % (i, msg.get("role"), content_summary))
						else:
							log.debug("Message %d (%s): %s" % (i, msg.get("role"), content))

				response = self.client.chat.completions.create(
					model=self.model,
					messages=self.messages,
					tools=tools,
					tool_choice="auto"
				)
				
				self._record_turn(response)
				
				message = response.choices[0].message
				tool_calls = message.tool_calls
				
				if message.content:
					self._log_info("Assistant: %s" % message.content)
					self._record_assistant_message(message.content)
					self.callbacks.assistant_message(message.content)
				
				# Add assistant message to history
				msg_dict = {"role": "assistant"}
				if message.content:
					msg_dict["content"] = message.content
				if tool_calls:
					msg_dict["tool_calls"] = []
					for tc in tool_calls:
						msg_dict["tool_calls"].append({
							"id": tc.id,
							"type": "function",
							"function": {"name": tc.function.name, "arguments": tc.function.arguments}
						})
				self.messages.append(msg_dict)

				if not tool_calls:
					self._log_info("No more tool calls. Task finished.")
					return message.content or _("Computer Use finished.")

				# Perform actions
				for index, tc in enumerate(tool_calls):
					if self.cancelled:
						return _("Task canceled")

					update = self._wait_if_paused()
					if self.cancelled:
						return _("Task canceled")
					if update is not None:
						skipped = self._skip_tool_calls(tool_calls[index:])
						self._add_resume_message(update, skipped)
						break

					if tc.function.name == "computer":
						action = json.loads(tc.function.arguments)

						if is_confirm_action(action):
							self._log_info("Tool Call: %s(%s)" % (tc.function.name, tc.function.arguments))
							approved = self._confirm_action(action)
							result_str = "Success" if approved else "Error: User rejected confirmation"
							self.messages.append({
								"role": "tool",
								"tool_call_id": tc.id,
								"content": compact_tool_result(action, result_str)
							})
							if not approved:
								self._log_info("Action rejected by user confirmation.")
								return _("Stopped before a risky action.")
							continue

						if action.get("action") == "screenshot":
							self._log_info("Tool Call: %s(%s)" % (tc.function.name, tc.function.arguments))
							# We take a screenshot automatically at the end of every turn,
							# so we can skip the explicit tool call execution to avoid double announcements.
							result_str = "Success"
						else:
							if (
								self.require_confirmation
								and not self.approve_all_actions_for_current_task
								and looks_risky([action])
							):
								if not self._confirm_description(describe_action(action, capture)):
									self._log_info("Action rejected by user confirmation.")
									return _("Stopped before a risky action.")
							
							try:
								self.runner.perform(
									[action],
									capture,
									before_execute=lambda action, tc=tc: self._log_info(
										"Tool Call: %s(%s)" % (tc.function.name, tc.function.arguments)
									),
								)
								result_str = "Success"
							except Exception as e:
								result_str = "Error: %s" % e
								log.error("Action execution failed: %s" % result_str)
						
						self.messages.append({
							"role": "tool",
							"tool_call_id": tc.id,
							"content": compact_tool_result(action, result_str)
						})
					else:
						log.warning("Unsupported tool call: %s" % tc.function.name)
						self.messages.append({
							"role": "tool",
							"tool_call_id": tc.id,
							"content": "Fail|%s|-|-" % tc.function.name
						})
				
				# Fresh screenshot after actions
				capture = self._append_screenshot()
				step += 1
				
		except Exception as exc:
			log.error("Computer Use session encountered an error", exc_info=True)
			self.error = str(exc)
			raise

	def _sanitize_messages(self, messages):
		sanitize_messages(messages, trim_conversation=self.trim_conversation)
		self._log_debug("Current message history length: %d" % len(messages))

	def record_action(self, label):
		self._record_action(label)

	def _confirm_action(self, action):
		if not self.require_confirmation or self.approve_all_actions_for_current_task:
			return True
		return self._confirm_description(confirm_action_description(action))

	def _confirm_description(self, description):
		if self.approve_all_actions_for_current_task:
			return True
		decision = self.callbacks.confirm_risky(description)
		if decision == APPROVAL_ALL:
			self.approve_all_actions_for_current_task = True
			return True
		return decision == APPROVAL_ONCE

	def _record_turn(self, response):
		usage = getattr(response, "usage", None)
		input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
		output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
		total_tokens = int(getattr(usage, "total_tokens", input_tokens + output_tokens) or 0)
		
		# Cached tokens handling
		cached_tokens = 0
		cached = getattr(usage, "prompt_tokens_details", None)
		if cached:
			cached_tokens = int(getattr(cached, "cached_tokens", 0) or 0)
			
		self.total_input_tokens += input_tokens
		self.total_cached_tokens += cached_tokens
		self.total_output_tokens += output_tokens
		self.total_tokens += total_tokens
		self.turns.append({
			"input": input_tokens,
			"cached": cached_tokens,
			"output": output_tokens,
			"total": total_tokens,
			"assistant_messages": [],
			"actions": [],
		})

	def _record_assistant_message(self, message):
		if not self.turns:
			self.turns.append({
				"input": 0,
				"cached": 0,
				"output": 0,
				"total": 0,
				"assistant_messages": [],
				"actions": [],
			})
		self.turns[-1].setdefault("assistant_messages", []).append(str(message or ""))

	def _record_action(self, label):
		if not self.turns:
			self.turns.append({
				"input": 0,
				"cached": 0,
				"output": 0,
				"total": 0,
				"assistant_messages": [],
				"actions": [],
			})
		self.turns[-1]["actions"].append(label)

	def format_log(self):
		lines = []
		for index, turn in enumerate(self.turns, start=1):
			lines.append(
				"Turn {index}: {total} tokens [input {input} (cache {cached}) output {output}]".format(
					index=index,
					total=turn["total"],
					input=turn["input"],
					cached=turn["cached"],
					output=turn["output"],
				)
			)
			for message in turn.get("assistant_messages", []):
				lines.extend(_format_log_block(_("Assistant"), message))
			lines.extend(turn["actions"])
		lines.append("")
		lines.append(
			"Total usage: {total} tokens [input {input} (cache {cached}) output {output}]".format(
				total=self.total_tokens,
				input=self.total_input_tokens,
				cached=self.total_cached_tokens,
				output=self.total_output_tokens,
			)
		)
		if self.error:
			lines.append("")
			lines.append(_("Error: {error}").format(error=self.error))

		if self.debug_logging and self.messages:
			# Log full conversation history to NVDA log instead of returning it in the report
			sanitized = []
			for msg in self.messages:
				m = msg.copy()
				content = m.get("content")
				if isinstance(content, list):
					new_content = []
					for item in content:
						if item.get("type") == "image_url":
							new_content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64,[IMAGE]"}})
						else:
							new_content.append(item)
					m["content"] = new_content
				sanitized.append(m)
			
			try:
				history_json = json.dumps(sanitized, indent=2, ensure_ascii=False)
				log.info("Computer Use: Full Conversation History (Debug):\n%s" % history_json)
			except Exception as e:
				log.error("Error serializing conversation history for debug log: %s" % e)

		return "\n".join(lines)
