# -*- coding: UTF-8 -*-

import logHandler
import threading
import builtins
import time

import addonHandler
import globalPluginHandler
import globalVars
import gui
from gui import guiHelper
from gui.settingsDialogs import SettingsPanel, SettingsDialog
import ui
import wx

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

from . import config_handler
from .openai_client import APPROVAL_ALL, APPROVAL_CANCEL, APPROVAL_ONCE, ComputerUseSession


log = logHandler.log
MIN_ACTION_SPEECH_SECONDS = 0.45
MAX_ACTION_SPEECH_SECONDS = 3.0
ACTION_SPEECH_CHARS_PER_SECOND = 18.0

try:
	addonHandler.initTranslation()
except addonHandler.AddonError:
	log.warning("Could not initialise Computer Use translations.")


class ComputerUseSettingsPanel(SettingsPanel):
	title = _("Computer Use")

	def makeSettings(self, settingsSizer):
		settings = config_handler.config["ComputerUse"]
		helper = guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
		self.base_url = helper.addLabeledControl(_("URL:"), wx.TextCtrl)
		self.base_url.SetValue(settings["base_url"])
		self.api_key = helper.addLabeledControl(_("API Key:"), wx.TextCtrl, style=wx.TE_PASSWORD)
		self.api_key.SetValue(settings["api_key"])
		
		# Model selection with Fetch button
		model_sizer = wx.BoxSizer(wx.HORIZONTAL)
		model_label = wx.StaticText(self, label=_("Model:"))
		model_sizer.Add(model_label, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=5)
		self.model = wx.TextCtrl(self, value=settings["model"])
		self.model.SetName(_("Model:"))
		model_sizer.Add(self.model, proportion=1, flag=wx.EXPAND | wx.RIGHT, border=5)
		self.fetch_models_btn = wx.Button(self, label=_("Fetch Models"))
		model_sizer.Add(self.fetch_models_btn)
		settingsSizer.Add(model_sizer, flag=wx.EXPAND | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)
		self.fetch_models_btn.Bind(wx.EVT_BUTTON, self.on_fetch_models)

		self.trim_conversation = helper.addItem(
			wx.CheckBox(self, label=_("Trim conversation (saves tokens)"))
		)
		self.trim_conversation.SetValue(bool(settings.get("trim_conversation", True)))
		self.debug_logging = helper.addItem(
			wx.CheckBox(self, label=_("Debug"))
		)
		self.debug_logging.SetValue(bool(settings.get("debug_logging", False)))
		self.speak_assistant_messages = helper.addItem(
			wx.CheckBox(self, label=_("Speak assistant messages"))
		)
		self.speak_assistant_messages.SetValue(bool(settings.get("speak_assistant_messages", True)))

	def on_fetch_models(self, event):
		api_key = self.api_key.GetValue().strip()
		base_url = self.base_url.GetValue().strip()
		
		try:
			wx.BeginBusyCursor()
			models = ComputerUseSession.fetch_available_models(api_key, base_url or None)
			if wx.IsBusy():
				wx.EndBusyCursor()
			
			if not models:
				gui.messageBox(_("The server returned an empty list of models."), _("No Models Found"), wx.OK | wx.ICON_INFORMATION, self)
				return
				
			menu = wx.Menu()
			for model in models:
				item = menu.Append(wx.ID_ANY, model)
				self.Bind(wx.EVT_MENU, lambda evt, m=model: self.model.SetValue(m), item)
			
			self.PopupMenu(menu)
			menu.Destroy()
		except Exception as e:
			if wx.IsBusy():
				wx.EndBusyCursor()
			
			error_msg = str(e)
			if "401" in error_msg:
				msg = _("Authentication failed. Please check your API key.")
			elif "404" in error_msg:
				msg = _("Base URL not found. Please check your URL configuration.")
			elif "connection" in error_msg.lower():
				msg = _("Network error. Could not connect to the server.")
			else:
				msg = _("Failed to fetch models: {error}").format(error=error_msg)
				
			gui.messageBox(msg, _("Connection Error"), wx.OK | wx.ICON_ERROR, self)

	def onSave(self):
		settings = config_handler.config["ComputerUse"]
		settings["api_key"] = self.api_key.GetValue()
		settings["base_url"] = self.base_url.GetValue()
		settings["model"] = self.model.GetValue()
		settings["trim_conversation"] = self.trim_conversation.GetValue()
		settings["debug_logging"] = self.debug_logging.GetValue()
		settings["speak_assistant_messages"] = self.speak_assistant_messages.GetValue()
		config_handler.config.write()


class TaskDialog(wx.Dialog):
	def __init__(self, parent, resume=False, approve_all_actions=False):
		title = _("Computer Use Paused") if resume else _("Computer Use")
		super().__init__(parent, title=title, size=(560, 320))
		self.resume = resume
		self.task = None
		self.approve_all_actions_for_task = False
		main = wx.BoxSizer(wx.VERTICAL)
		if resume:
			label_text = _("New instructions for the task (optional):")
		else:
			label_text = _("Task to perform in the foreground application:")
		label = wx.StaticText(self, label=label_text)
		main.Add(label, flag=wx.LEFT | wx.RIGHT | wx.TOP, border=guiHelper.BORDER_FOR_DIALOGS)
		self.prompt = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_RICH, size=(520, 180))
		main.Add(self.prompt, proportion=1, flag=wx.EXPAND | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)
		self.approve_all_actions = wx.CheckBox(self, label=_("Approve All actions for this task"))
		self.approve_all_actions.SetValue(bool(approve_all_actions))
		main.Add(self.approve_all_actions, flag=wx.LEFT | wx.RIGHT | wx.BOTTOM, border=guiHelper.BORDER_FOR_DIALOGS)
		buttons = self.CreateButtonSizer(wx.OK | wx.CANCEL)
		self.FindWindowById(wx.ID_OK).SetLabel(_("Resume") if resume else _("Perform"))
		main.Add(buttons, flag=wx.ALIGN_RIGHT | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)
		self.SetSizer(main)
		self.Bind(wx.EVT_BUTTON, self.on_perform, id=wx.ID_OK)
		self.prompt.SetFocus()

	def on_perform(self, event):
		task = self.prompt.GetValue().strip()
		if not task and not self.resume:
			gui.messageBox(_("Enter a task first."), _("Computer Use"), wx.OK | wx.ICON_WARNING, self)
			return
		self.task = task
		self.approve_all_actions_for_task = self.approve_all_actions.GetValue()
		self.EndModal(wx.ID_OK)


class ComputerUseApprovalDialog(wx.Dialog):
	def __init__(self, parent, action):
		super().__init__(parent, title=_("Approve Computer Use Action?"))
		main = wx.BoxSizer(wx.VERTICAL)
		label = wx.StaticText(self, label=_("Computer Use is about to perform a potentially risky action:"))
		main.Add(label, flag=wx.LEFT | wx.RIGHT | wx.TOP, border=guiHelper.BORDER_FOR_DIALOGS)

		action_text = wx.StaticText(self, label=action)
		action_text.Wrap(520)
		main.Add(action_text, flag=wx.EXPAND | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)

		buttons = wx.BoxSizer(wx.HORIZONTAL)
		cancel = wx.Button(self, wx.ID_CANCEL, _("Cancel"))
		approve_once = wx.Button(self, label=_("Approve Once"))
		approve_all = wx.Button(self, label=_("Approve All"))
		buttons.AddStretchSpacer()
		buttons.Add(cancel, flag=wx.RIGHT, border=5)
		buttons.Add(approve_once, flag=wx.RIGHT, border=5)
		buttons.Add(approve_all)
		main.Add(buttons, flag=wx.EXPAND | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)

		self.SetSizerAndFit(main)
		self.SetMinSize((560, self.GetSize().height))
		cancel.Bind(wx.EVT_BUTTON, lambda event: self.EndModal(wx.ID_CANCEL))
		approve_once.Bind(wx.EVT_BUTTON, lambda event: self.EndModal(wx.ID_OK))
		approve_all.Bind(wx.EVT_BUTTON, lambda event: self.EndModal(wx.ID_YES))
		approve_once.SetDefault()
		approve_once.SetFocus()


class _Callbacks:
	def __init__(self, plugin):
		self.plugin = plugin

	def confirm_risky(self, description):
		return self.plugin.confirm_risky(description)

	def assistant_message(self, message):
		return self.plugin.assistant_message(message)

	def action_performed(self, speech_label, log_label):
		return self.plugin.action_performed(speech_label, log_label)

	def task_paused(self):
		return self.plugin.task_paused()


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	scriptCategory = _("Computer Use")

	def __init__(self, *args, **kwargs):
		super(GlobalPlugin, self).__init__(*args, **kwargs)
		if globalVars.appArgs.secure:
			raise RuntimeError("Computer Use cannot run on secure screens")
		config_handler.load_config()
		gui.settingsDialogs.NVDASettingsDialog.categoryClasses.append(ComputerUseSettingsPanel)
		self.session = None
		self.worker = None
		self.cancel_worker = None
		self._control_dialog_open = False
		self._runtime_warning_agreed = False

	def terminate(self):
		try:
			gui.settingsDialogs.NVDASettingsDialog.categoryClasses.remove(ComputerUseSettingsPanel)
		except ValueError:
			pass
		if self.session is not None:
			self.session.cancel()
		super().terminate()

	def report_status(self, message):
		ui.message(message)

	def assistant_message(self, message):
		settings = config_handler.config["ComputerUse"]
		if bool(settings.get("speak_assistant_messages", True)):
			self.speak_and_wait(message)

	def action_performed(self, speech_label, log_label):
		if self.session is not None:
			self.session.record_action(log_label)
		self.speak_and_wait(
			speech_label,
			minimum_duration=self._action_speech_duration(speech_label),
		)

	def task_paused(self):
		wx.CallAfter(
			ui.message,
			_("Computer Use paused. Press NVDA+Shift+Control+U to resume or cancel."),
		)

	def speak_and_wait(self, message, minimum_duration=0.0):
		message = str(message or "")
		done = threading.Event()
		# Allow up to 30 seconds for speech to finish, especially if there's a backlog.
		timeout = max(5.0, min(30.0, 2.0 + len(message) / 5.0))
		log.info("Speak: %s" % message)
		start_time = time.monotonic()

		def on_done():
			done.set()

		def speak():
			try:
				from speech.commands import CallbackCommand
				import speech
				speak_func = getattr(speech, "speak", None)
				if speak_func is None:
					from speech import speech as speech_module
					speak_func = speech_module.speak
				speak_func([message, CallbackCommand(on_done, name="ComputerUseActionComplete")])
			except Exception:
				log.exception("Unable to use speech callback; falling back to timed action announcement")
				ui.message(message)
				wx.CallLater(int(timeout * 1000), on_done)

		wx.CallAfter(speak)
		done.wait(timeout + 1.0)
		remaining = float(minimum_duration) - (time.monotonic() - start_time)
		if remaining > 0:
			time.sleep(remaining)

	def _action_speech_duration(self, message):
		message = str(message or "")
		if not message:
			return 0.0
		return max(
			MIN_ACTION_SPEECH_SECONDS,
			min(MAX_ACTION_SPEECH_SECONDS, len(message) / ACTION_SPEECH_CHARS_PER_SECOND),
		)

	def confirm_risky(self, description):
		result = {"value": APPROVAL_CANCEL}
		done = threading.Event()

		def ask():
			dialog = ComputerUseApprovalDialog(gui.mainFrame, description)
			try:
				response = dialog.ShowModal()
			finally:
				dialog.Destroy()

			if response == wx.ID_OK:
				result["value"] = APPROVAL_ONCE
			elif response == wx.ID_YES:
				result["value"] = APPROVAL_ALL
			else:
				result["value"] = APPROVAL_CANCEL
			done.set()

		wx.CallAfter(ask)
		done.wait()
		return result["value"]

	def make_runtime_warning_dialog(self):
		msg = _(
			"This add-on uses an AI model to control your computer's mouse and keyboard. "
			"The author is not responsible for any irreversible actions, data loss, or "
			"other damages this add-on may perform or cause. Please use this tool "
			"responsibly and always monitor the add-on while it is running."
		)
		title = _("USE AT YOUR OWN RISK")
		dialog = wx.MessageDialog(gui.mainFrame, msg, title, wx.YES_NO | wx.ICON_WARNING)
		dialog.SetYesNoLabels(_("Agree"), _("Disagree"))
		return dialog

	def script_open_task_dialog(self, gesture):
		if self.worker is not None and self.worker.is_alive():
			self._control_running_task()
			return
		settings = config_handler.config["ComputerUse"]
		if not settings["api_key"]:
			ui.message(_("Set your OpenAI API key in NVDA Settings, Computer Use."))
			return
		if self._runtime_warning_agreed:
			self.open_task_dialog()
			return

		dialog = self.make_runtime_warning_dialog()

		def callback(result):
			if result != wx.ID_YES:
				return
			self._runtime_warning_agreed = True
			wx.CallAfter(self.open_task_dialog)

		gui.runScriptModalDialog(dialog, callback)

	def _control_running_task(self):
		session = self.session
		if session is None or session.cancelled or self._control_dialog_open:
			return
		if self.cancel_worker is not None and self.cancel_worker.is_alive():
			return
		if session.pause_requested:
			self._open_resume_dialog(session)
		else:
			self._open_pause_dialog(session)

	def _open_pause_dialog(self, session):
		dialog = wx.MessageDialog(
			gui.mainFrame,
			_("Pause or cancel the running Computer Use task?"),
			_("Computer Use"),
			wx.YES_NO | wx.CANCEL | wx.ICON_QUESTION,
		)
		dialog.SetYesNoCancelLabels(_("Pause"), _("Cancel Task"), _("Keep Running"))
		self._control_dialog_open = True

		def callback(result):
			self._control_dialog_open = False
			if self.session is not session or session.cancelled:
				return
			if result == wx.ID_YES:
				session.request_pause()
				ui.message(_("Pausing Computer Use after the current step."))
			elif result == wx.ID_NO:
				self._start_cancel_worker()

		gui.runScriptModalDialog(dialog, callback)

	def _open_resume_dialog(self, session):
		dialog = TaskDialog(
			gui.mainFrame,
			resume=True,
			approve_all_actions=session.approve_all_actions_for_current_task,
		)
		dialog.Raise()
		self._control_dialog_open = True

		def callback(result):
			self._control_dialog_open = False
			if self.session is not session or session.cancelled:
				return
			if result == wx.ID_OK:
				session.resume(
					instruction=dialog.task,
					approve_all_actions=dialog.approve_all_actions_for_task,
				)
			else:
				self._start_cancel_worker()

		gui.runScriptModalDialog(dialog, callback)

	def _start_cancel_worker(self):
		if self.cancel_worker is not None and self.cancel_worker.is_alive():
			return
		self.cancel_worker = threading.Thread(target=self._cancel_running_task, daemon=True)
		self.cancel_worker.start()

	def _cancel_running_task(self):
		self.speak_and_wait(_("Canceling computer use."))
		if self.session is not None:
			self.session.cancel()

	def open_task_dialog(self):
		if self.worker is not None and self.worker.is_alive():
			return
		settings = config_handler.config["ComputerUse"]
		if not settings["api_key"]:
			ui.message(_("Set your OpenAI API key in NVDA Settings, Computer Use."))
			return
		dialog = TaskDialog(gui.mainFrame)
		dialog.Raise()

		def callback(result):
			if result != wx.ID_OK or not dialog.task:
				return
			self.start_task(dialog.task, approve_all_actions=dialog.approve_all_actions_for_task)

		gui.runScriptModalDialog(dialog, callback)
	script_open_task_dialog.__doc__ = _("Open a prompt to perform a task in the foreground application using OpenAI Computer Use. While a task is running, pause, resume or cancel it.")

	def start_task(self, task, approve_all_actions=False):
		settings = config_handler.config["ComputerUse"]
		try:
			self.session = ComputerUseSession(
				api_key=settings["api_key"],
				base_url=settings.get("base_url"),
				model=settings["model"],
				require_confirmation=True,
				approve_all_actions=bool(approve_all_actions),
				trim_conversation=bool(settings.get("trim_conversation", True)),
				debug_logging=bool(settings.get("debug_logging", False)),
				callbacks=_Callbacks(self),
			)
		except Exception as exc:
			log.exception("Failed to initialize Computer Use session")
			self.show_run_log(
				_("Computer Use failed: {error}").format(error=str(exc)),
				_("Error: {error}").format(error=str(exc))
			)
			return
		self.worker = threading.Thread(target=self._run_task, args=(task,), daemon=True)
		self.worker.start()

	def _run_task(self, task):
		log_text = ""
		try:
			result = self.session.run(task)
			log_text = self.session.format_log()
		except Exception as exc:
			log.exception("Computer Use task failed")
			result = _("Computer Use failed: {error}").format(error=str(exc))
			if self.session is not None:
				log_text = self.session.format_log()
		wx.CallAfter(self.show_run_log, result, log_text)

	def show_run_log(self, result, log_text):
		ui.message(result)
		if not log_text:
			log_text = _("No Computer Use actions were logged.")
		ui.browseableMessage(log_text, _("Computer Use log"), False)

	__gestures = {
		"kb:shift+control+NVDA+u": "open_task_dialog",
	}
