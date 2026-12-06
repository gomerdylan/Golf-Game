extends SceneTree


func _initialize() -> void:
	call_deferred("_check")


func _check() -> void:
	var state = root.get_node("RunState")
	var sandbox = load("res://main.tscn").instantiate()
	root.add_child(sandbox)
	sandbox._toggle_character_screen()
	assert(sandbox.character_panel.visible)
	assert(sandbox.perks_panel.get_parent() == sandbox.character_panel)
	sandbox.consistency_perk.pressed.emit()
	sandbox.consistency_perk.pressed.emit()
	assert("Control: 64% spread" in sandbox.character_text.text)
	assert(is_equal_approx(sandbox._physics_settings()["modifiers"]["dispersion_multiplier"], 0.64))
	sandbox.power_perk.pressed.emit()
	sandbox.power_perk.pressed.emit()
	assert(is_equal_approx(sandbox._physics_settings()["modifiers"]["speed_multiplier"], 1.2))
	var right_click := InputEventMouseButton.new()
	right_click.button_index = MOUSE_BUTTON_RIGHT
	right_click.pressed = true
	sandbox.spin_perk.gui_input.emit(right_click)
	assert(is_equal_approx(sandbox._physics_settings()["modifiers"]["spin_multiplier"], 0.8))
	sandbox.free()
	state.start_new_campaign()
	var game = load("res://main.tscn").instantiate()
	root.add_child(game)
	assert(state.unlocked_clubs == ["5iron"])
	assert(is_equal_approx(game._physics_settings()["mishit_chance"], 0.25))
	assert(game.course_selector.item_count == 9)
	for index in range(18):
		assert(game.current_course_id == game.course_ids[index % 9])
		var tee: Vector2 = game.course_configs[game.current_course_id]["tee_xy_m"]
		assert(is_finite(game.course_terrain.data.get_height(Vector3(-tee.y, 0, -tee.x))))
		game.pending_status = game.STATUS_AT_REST
		game.pending_surface = game.SURFACE_GREEN
		game.stroke_count = 1 if index >= 9 else 0
		game._finish_shot()
		if index == 8:
			assert(game.scorecard_panel.visible and not game.upgrade_overlay.visible)
			assert(game.scorecard_close.text == "CONTINUE")
			game.scorecard_close.pressed.emit()
		if index < 17:
			assert(game.upgrade_overlay.visible)
			game.upgrade_cards.get_child(-1).pressed.emit()
			await process_frame
	assert(state.hole_scores.size() == 18)
	assert(state.collected_upgrades.size() == 17)
	assert(game.scorecard_panel.visible and not game.upgrade_overlay.visible)
	assert("Subtotal     9" in game.scorecard_text.text)
	assert("Subtotal     18" in game.scorecard_text.text)
	assert(state.total_score == 27)
	print("Campaign completed both nines with 17 upgrades")
	quit()
